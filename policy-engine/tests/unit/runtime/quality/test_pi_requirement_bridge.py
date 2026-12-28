"""A PI candidate reaches a selected requirement report without gaining authority."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from polisyos.core.artifacts import (
    ArtifactOwnershipError,
    ArtifactTenantContextInfo,
    FileSystemCAS,
    load_core_json_artifact,
)
from polisyos.core.security import (
    AccessScope,
    reset_current_access_scope,
    set_current_access_scope,
    tenant_scope,
)
from polisyos.data_requirement import DataRequirementCompiler
from polisyos.runtime.http.resilience import guard_runtime_cas
from polisyos.runtime.quality.pi_requirement_bridge import (
    PIRequirementTransferError,
    persist_pi_requirement_binding,
    verify_pi_requirement_binding,
)
from polisyos.scientist.agent.pi import LLMPIAgent
from polisyos.scientist.orchestration.llm.gateway_client import GatewayLLMResponse, GatewayUsage


class _Client:
    def __init__(self, domain: str | None) -> None:
        payload: dict[str, object] = {"frame_id": "same-case", "problem_statement": "Plan access"}
        if domain is not None:
            payload["domain"] = domain
        self.payload = json.dumps({"problem_frame": payload})

    async def generate(self, **_kwargs: object) -> GatewayLLMResponse:
        return GatewayLLMResponse(content=self.payload, usage=GatewayUsage(), raw={})


class _UnavailableOwnerStore:
    def with_ambient_ownership_enforcement(self) -> None:
        raise RuntimeError("owner_unavailable")


@pytest.mark.asyncio
async def test_guarded_runtime_store_keeps_the_selected_tenant(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas").with_ambient_ownership_enforcement()
    guarded = guard_runtime_cas(store)
    owner = ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a")
    frame = await LLMPIAgent(_Client(None)).create_problem_frame("Plan access")
    try:
        with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
            binding = persist_pi_requirement_binding(
                guarded,
                frame,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
            assert binding.domain_status == "unknown"
            assert guarded.get_manifest(binding.source_ref).tenant_context == owner
    finally:
        guarded.close()


@pytest.mark.asyncio
async def test_compiler_rejection_is_exposed_as_typed_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a")
    frame = await LLMPIAgent(_Client("river access")).create_problem_frame("Plan access")

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise ValueError("compiler_candidate_refused")

    monkeypatch.setattr(DataRequirementCompiler, "compile_for_pi_scenario", refuse)
    with (
        tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id),
        pytest.raises(PIRequirementTransferError, match="pi_requirement_compile_refused") as exc,
    ):
        persist_pi_requirement_binding(
            store,
            frame,
            tenant_context=owner,
            expected_request="Plan access",
            expected_domain_hint=None,
        )
    assert exc.value.failure["code"] == "pi_requirement_compile_refused"


@pytest.mark.asyncio
async def test_unknown_and_new_domains_reach_selected_cas_report(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a")
    long_name = "x" * 1025
    frames = [
        await LLMPIAgent(_Client(domain)).create_problem_frame("Plan access")
        for domain in (None, "river access", "coastal access", long_name)
    ]
    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        bindings = [
            persist_pi_requirement_binding(
                store,
                frame,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
            for frame in frames
        ]
        assert [binding.domain_status for binding in bindings] == [
            "unknown",
            "candidate",
            "candidate",
            "candidate",
        ]
        assert len({str(binding.source_ref.artifact_id) for binding in bindings}) == 4
        assert all(binding.source_ref.manifest_profile_sha256 for binding in bindings)
        assert all(
            binding.requirement_binding.compiler_report_ref.manifest_profile_sha256
            for binding in bindings
        )
        for frame, binding in zip(frames, bindings, strict=True):
            assert (
                verify_pi_requirement_binding(
                    store,
                    frame,
                    binding,
                    tenant_context=owner,
                    expected_request="Plan access",
                    expected_domain_hint=None,
                )
                == binding
            )
            assert store.get_manifest(binding.source_ref).tenant_context == owner
            assert (
                store.get_manifest(binding.requirement_binding.compiler_report_ref).tenant_context
                == owner
            )
            source = load_core_json_artifact(store, binding.source_ref)
            assert source["source_provenance"] == "consumer_asserted"
            assert source["authoritative_for"] == []
            report = load_core_json_artifact(store, binding.requirement_binding.compiler_report_ref)
            domain = report["metadata"]["scenario_domain_resolution"]
            assert domain["status"] == binding.domain_status
            assert domain["pi_source_sha256"] == str(binding.source_ref.artifact_id)
            assert domain["authoritative_for"] == []
            assert domain["source_provenance"] == "consumer_asserted"
            scoped_store = store.for_tenant(owner.tenant_id, owner.cell_id)
            assert (
                load_core_json_artifact(
                    scoped_store, binding.requirement_binding.compiler_report_ref
                )
                == report
            )
        first = load_core_json_artifact(store, bindings[1].requirement_binding.compiler_report_ref)
        second = load_core_json_artifact(store, bindings[2].requirement_binding.compiler_report_ref)
        assert (
            first["metadata"]["scenario_domain_resolution"]["candidate_identity_ref"]
            != second["metadata"]["scenario_domain_resolution"]["candidate_identity_ref"]
        )
        last = load_core_json_artifact(store, bindings[3].requirement_binding.compiler_report_ref)
        assert last["metadata"]["scenario_domain_resolution"]["candidate_identity"]["name"] == (
            long_name
        )


@pytest.mark.asyncio
async def test_removed_or_substituted_source_is_refused_before_use(tmp_path: Path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    owner = ArtifactTenantContextInfo(tenant_id="tenant-a", cell_id="cell-a")
    first = await LLMPIAgent(_Client("river access")).create_problem_frame("Plan access")
    second = await LLMPIAgent(_Client("coastal access")).create_problem_frame("Plan access")
    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        first_binding = persist_pi_requirement_binding(
            store,
            first,
            tenant_context=owner,
            expected_request="Plan access",
            expected_domain_hint=None,
        )
        second_binding = persist_pi_requirement_binding(
            store,
            second,
            tenant_context=owner,
            expected_request="Plan access",
            expected_domain_hint=None,
        )
        with pytest.raises(PIRequirementTransferError, match="pi_original_request_mismatch"):
            persist_pi_requirement_binding(
                store,
                first,
                tenant_context=owner,
                expected_request="Other request",
                expected_domain_hint=None,
            )
        with pytest.raises(PIRequirementTransferError, match="pi_domain_hint_mismatch"):
            persist_pi_requirement_binding(
                store,
                first,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint="economic",
            )
        with pytest.raises(
            PIRequirementTransferError, match="pi_requirement_store_scope_not_established"
        ):
            persist_pi_requirement_binding(
                object(),  # type: ignore[arg-type]
                first,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        with pytest.raises(
            PIRequirementTransferError, match="pi_requirement_store_scope_not_established"
        ):
            persist_pi_requirement_binding(
                _UnavailableOwnerStore(),  # type: ignore[arg-type]
                first,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        missing = replace(
            first,
            context={
                key: value for key, value in first.context.items() if key != "domain_resolution"
            },
        )
        with pytest.raises(PIRequirementTransferError, match="pi_domain_resolution_missing"):
            persist_pi_requirement_binding(
                store,
                missing,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        with pytest.raises(PIRequirementTransferError, match="pi_frame_source_mismatch"):
            verify_pi_requirement_binding(
                store,
                second,
                first_binding,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        later = replace(first, created_at=first.created_at + timedelta(seconds=1))
        with pytest.raises(PIRequirementTransferError, match="pi_frame_source_mismatch"):
            verify_pi_requirement_binding(
                store,
                later,
                first_binding,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        swapped_source = first_binding.model_copy(update={"source_ref": second_binding.source_ref})
        with pytest.raises(PIRequirementTransferError, match="pi_frame_source_mismatch"):
            verify_pi_requirement_binding(
                store,
                first,
                swapped_source,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        swapped_report = first_binding.model_copy(
            update={"requirement_binding": second_binding.requirement_binding}
        )
        with pytest.raises(PIRequirementTransferError, match="pi_requirement_report_mismatch"):
            verify_pi_requirement_binding(
                store,
                first,
                swapped_report,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        forged_authority = first_binding.model_copy(update={"authoritative_for": ("publication",)})
        with pytest.raises(PIRequirementTransferError, match="pi_requirement_binding_invalid"):
            verify_pi_requirement_binding(
                store,
                first,
                forged_authority,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )

    other = ArtifactTenantContextInfo(tenant_id="tenant-b", cell_id="cell-b")
    with tenant_scope(None, tenant_id=other.tenant_id, cell_id=other.cell_id):
        other_store = store.for_tenant(other.tenant_id, other.cell_id)
        with pytest.raises(ArtifactOwnershipError):
            other_store.get_manifest(first_binding.requirement_binding.compiler_report_ref)
        with pytest.raises(PIRequirementTransferError, match="pi_requirement_owner_mismatch"):
            verify_pi_requirement_binding(
                store,
                first,
                first_binding,
                tenant_context=other,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
        other_binding = persist_pi_requirement_binding(
            store,
            first,
            tenant_context=other,
            expected_request="Plan access",
            expected_domain_hint=None,
        )
        assert other_binding.source_ref.artifact_id != first_binding.source_ref.artifact_id
        assert (
            other_binding.requirement_binding.compiler_report_ref.artifact_id
            != first_binding.requirement_binding.compiler_report_ref.artifact_id
        )

    with tenant_scope(None, tenant_id=owner.tenant_id, cell_id=owner.cell_id):
        token = set_current_access_scope(
            AccessScope.for_service(
                tenant_id=other.tenant_id,
                cell_id=other.cell_id,
                spiffe_id="spiffe://policyos/test",
            )
        )
        try:
            with pytest.raises(PIRequirementTransferError, match="pi_requirement_owner_mismatch"):
                persist_pi_requirement_binding(
                    store,
                    first,
                    tenant_context=owner,
                    expected_request="Plan access",
                    expected_domain_hint=None,
                )
        finally:
            reset_current_access_scope(token)
        source_blob, _manifest = store._paths(first_binding.source_ref.artifact_id)
        source_blob.unlink()
        with pytest.raises(PIRequirementTransferError, match="pi_frame_source_unreadable"):
            verify_pi_requirement_binding(
                store,
                first,
                first_binding,
                tenant_context=owner,
                expected_request="Plan access",
                expected_domain_hint=None,
            )
