from __future__ import annotations

# ruff: noqa: S101
import sys
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path

import pytest
from pydantic import Field, ValidationError

from polisyos.core.contracts import (
    CORE_FORBIDDEN_CURRENT_USES as CORE_CORE_FORBIDDEN_CURRENT_USES,
)
from polisyos.core.contracts import (
    MEMORY_FORBIDDEN_CURRENT_USES as CORE_MEMORY_FORBIDDEN_CURRENT_USES,
)
from polisyos.core.contracts import (
    MEMORY_FUTURE_AUTHORITY_USES as CORE_MEMORY_FUTURE_AUTHORITY_USES,
)
from polisyos.core.contracts import (
    MEMORY_INFLUENCE_RECORD_KIND as CORE_MEMORY_INFLUENCE_RECORD_KIND,
)
from polisyos.core.contracts import (
    MEMORY_INFLUENCE_SCHEMA_VERSION as CORE_MEMORY_INFLUENCE_SCHEMA_VERSION,
)
from polisyos.core.contracts import (
    MemoryInfluenceRecord as CoreMemoryInfluenceRecord,
)
from polisyos.core.contracts import (
    _payload_provenance_values as core_payload_provenance_values,
)
from polisyos.core.contracts import (
    _ProvenancePayloadError as CoreProvenancePayloadError,
)
from polisyos.core.contracts import (
    assert_memory_influence_not_claim_evidence as core_assert_memory_influence_not_claim_evidence,
)
from polisyos.core.contracts import (
    build_memory_influence_record as core_build_memory_influence_record,
)
from polisyos.core.contracts import (
    is_memory_influence_ref as core_is_memory_influence_ref,
)
from polisyos.runtime.quality import MemoryInfluenceRecord as RuntimeQualityMemoryInfluenceRecord
from polisyos.runtime.quality.claim_registry import normalize_runtime_claim_registry
from polisyos.runtime.quality.memory_influence import (
    CORE_FORBIDDEN_CURRENT_USES,
    MEMORY_FORBIDDEN_CURRENT_USES,
    MEMORY_FUTURE_AUTHORITY_USES,
    MEMORY_INFLUENCE_RECORD_KIND,
    MEMORY_INFLUENCE_SCHEMA_VERSION,
    MemoryInfluenceRecord,
    assert_memory_influence_not_claim_evidence,
    build_memory_influence_record,
    is_memory_influence_ref,
    memory_influence_claim_evidence_issues,
)
from polisyos.runtime.quality.memory_influence import (
    _payload_provenance_values as runtime_payload_provenance_values,
)
from polisyos.runtime.quality.memory_influence import (
    _ProvenancePayloadError as RuntimeProvenancePayloadError,
)
from polisyos.scientist.orchestration.memory import (
    BALANCED_MEMORY_LESSON_SCHEMA_VERSION,
    BalancedMemoryAuthorityBoundary,
    BalancedMemoryKind,
    BalancedMemoryRecord,
    BalancedMemoryScope,
    MemoryApplicabilityContext,
    MemorySourceKind,
    MemoryVisibility,
    build_balanced_memory_record,
)


def _success_memory() -> BalancedMemoryRecord:
    return build_balanced_memory_record(
        kind=BalancedMemoryKind.SUCCESS,
        summary="Reviewer-confirmed source triangulation improved future search coverage.",
        pattern_type="source_triangulation_success",
        stage_name="evidence_review",
        source_run_id="run-success",
        candidate_hash="candidate-success",
        scope=BalancedMemoryScope(
            visibility=MemoryVisibility.DOMAIN,
            domain="tax",
            expires_at=datetime.now(UTC) + timedelta(days=30),
        ),
        source_kind=MemorySourceKind.HUMAN_REVIEW,
    )


def test_runtime_compatibility_exports_are_core_contract_identities() -> None:
    assert MemoryInfluenceRecord is CoreMemoryInfluenceRecord
    assert RuntimeQualityMemoryInfluenceRecord is CoreMemoryInfluenceRecord
    assert assert_memory_influence_not_claim_evidence is (
        core_assert_memory_influence_not_claim_evidence
    )
    assert build_memory_influence_record is core_build_memory_influence_record
    assert is_memory_influence_ref is core_is_memory_influence_ref
    assert RuntimeProvenancePayloadError is CoreProvenancePayloadError
    assert runtime_payload_provenance_values is core_payload_provenance_values

    assert MEMORY_INFLUENCE_SCHEMA_VERSION == CORE_MEMORY_INFLUENCE_SCHEMA_VERSION
    assert MEMORY_INFLUENCE_SCHEMA_VERSION == "policyos.runtime.quality.memory_influence_record.v1"
    assert MEMORY_INFLUENCE_RECORD_KIND == CORE_MEMORY_INFLUENCE_RECORD_KIND
    assert MEMORY_INFLUENCE_RECORD_KIND == "runtime.quality.memory_influence"
    assert MEMORY_FORBIDDEN_CURRENT_USES is CORE_MEMORY_FORBIDDEN_CURRENT_USES
    assert MEMORY_FUTURE_AUTHORITY_USES is CORE_MEMORY_FUTURE_AUTHORITY_USES
    assert CORE_FORBIDDEN_CURRENT_USES is CORE_CORE_FORBIDDEN_CURRENT_USES
    assert CORE_FORBIDDEN_CURRENT_USES == (
        "current_claim_evidence",
        "current_claim_closure",
        "claim_support",
        "claim_refutation",
    )
    assert BalancedMemoryAuthorityBoundary.model_fields["may_not_use_for"].default is (
        CORE_MEMORY_FORBIDDEN_CURRENT_USES
    )
    assert BALANCED_MEMORY_LESSON_SCHEMA_VERSION == "2.0"

    record = build_memory_influence_record(
        _success_memory(),
        run_id="run-target",
        context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
        contamination_check_ref="quality_evidence/memory_contamination_pass.json",
    )
    assert record.schema_version == "policyos.runtime.quality.memory_influence_record.v1"
    assert record.record_kind == "runtime.quality.memory_influence"
    assert CoreMemoryInfluenceRecord.model_validate_json(record.model_dump_json()) == record


def test_success_memory_influence_guides_search_and_review_but_not_claim_evidence() -> None:
    record = build_memory_influence_record(
        _success_memory(),
        run_id="run-target",
        context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
        contamination_check_ref="quality_evidence/memory_contamination_pass.json",
    )

    assert record.memory_kind == BalancedMemoryKind.SUCCESS
    assert record.influence_modes == ("guide_search", "guide_review")
    assert "future_search" in record.authoritative_for
    assert "future_review" in record.authoritative_for
    assert is_memory_influence_ref(record.record_id)
    assert set(record.may_not_use_for) >= {
        "current_claim_evidence",
        "current_claim_closure",
        "claim_support",
        "claim_refutation",
    }
    assert_memory_influence_not_claim_evidence(record)


def test_memory_influence_record_rejects_current_evidence_slots() -> None:
    with pytest.raises(ValidationError, match="memory influence cannot carry current evidence"):
        MemoryInfluenceRecord(
            run_id="run-target",
            memory_id="memory-success",
            memory_kind=BalancedMemoryKind.SUCCESS,
            source_run_id="run-success",
            source_kind=MemorySourceKind.HUMAN_REVIEW,
            source_status="verified",
            influence_modes=("guide_search",),
            authoritative_for=("future_search",),
            may_not_use_for=(
                "current_claim_evidence",
                "current_claim_closure",
                "claim_support",
                "claim_refutation",
            ),
            scope={"visibility": "domain", "domain": "tax"},
            contamination_check_ref="quality_evidence/memory_contamination_pass.json",
            evidence_slot_refs=("claim-a:evidence-ref",),
        )


def test_undeclared_marker_inside_typed_memory_record_fails_closed() -> None:
    record = build_memory_influence_record(
        _success_memory(),
        run_id="run-target",
        context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
        contamination_check_ref="quality_evidence/memory_contamination_pass.json",
    ).model_copy(
        update={
            "metadata": {
                "policy_fact_ref": "memory-influence:undeclared-position",
            }
        }
    )

    with pytest.raises(ValueError, match="outside owner-declared position"):
        assert_memory_influence_not_claim_evidence(record)


def test_caller_subclass_cannot_extend_declared_memory_positions() -> None:
    class CallerWidenedMemoryRecord(MemoryInfluenceRecord):
        caller_widened_position: str = Field(
            default="memory-influence:caller-widened",
            json_schema_extra={"memory_influence_bearing_position": True},
        )

    payload = build_memory_influence_record(
        _success_memory(),
        run_id="run-target",
        context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
        contamination_check_ref="quality_evidence/memory_contamination_pass.json",
    ).model_dump(mode="python")

    with pytest.raises(ValueError, match="outside owner-declared position"):
        CallerWidenedMemoryRecord.model_validate(payload)


def test_memory_marker_in_unordered_container_fails_closed() -> None:
    novel_key = f"runtime_invented_unordered_position_{id(object())}"
    issues = memory_influence_claim_evidence_issues(
        {novel_key: {"memory-influence:prior-policy-fact"}},
        claim_id="claim-unordered",
    )

    assert issues
    assert issues[0]["code"] == "memory_influence_payload_provenance_unknown"
    assert issues[0]["evidence_slot"] == novel_key


@pytest.mark.parametrize(
    "opaque_value",
    [b"memory-influence:prior-policy-fact", object()],
    ids=["bytes", "opaque-object"],
)
def test_unknown_memory_payload_value_fails_closed(opaque_value: object) -> None:
    novel_key = f"runtime_invented_opaque_position_{id(opaque_value)}"
    issues = memory_influence_claim_evidence_issues(
        {novel_key: opaque_value},
        claim_id="claim-opaque",
    )

    assert issues
    assert issues[0]["code"] == "memory_influence_payload_provenance_unknown"
    assert issues[0]["evidence_slot"] == novel_key


def test_typed_memory_record_rejects_opaque_marker_carrier() -> None:
    with pytest.raises(ValueError, match="unsupported provenance payload value"):
        build_memory_influence_record(
            _success_memory(),
            run_id="run-target",
            context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
            contamination_check_ref="quality_evidence/memory_contamination_pass.json",
            metadata={"opaque": b"memory-influence:prior-policy-fact"},
        )


def test_llm_candidate_memory_cannot_emit_active_influence_record() -> None:
    memory = build_balanced_memory_record(
        kind=BalancedMemoryKind.OPPORTUNITY,
        summary="The drafter guessed there may be an unseen fiscal-risk analogy.",
        pattern_type="speculative_fiscal_analogy",
        stage_name="draft_review",
        source_run_id="run-source",
        candidate_hash="candidate-llm",
        scope=BalancedMemoryScope(visibility=MemoryVisibility.DOMAIN, domain="tax"),
        source_kind=MemorySourceKind.LLM_CANDIDATE,
    )

    with pytest.raises(ValueError, match="llm_candidate_unverified"):
        build_memory_influence_record(
            memory,
            run_id="run-target",
            context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
            contamination_check_ref="quality_evidence/memory_contamination_pass.json",
        )


def test_contaminated_memory_cannot_emit_influence_record() -> None:
    memory = build_balanced_memory_record(
        kind=BalancedMemoryKind.SUCCESS,
        summary="Hidden suite memory should be rejected before future routing.",
        pattern_type="contaminated_success",
        stage_name="semantic_eval",
        source_run_id="run-source",
        candidate_hash="candidate-contaminated",
        scope=BalancedMemoryScope(visibility=MemoryVisibility.DOMAIN, domain="tax"),
        source_kind=MemorySourceKind.DETERMINISTIC_PRODUCER,
        metadata={"hidden_suite_id": "hidden-suite"},
    )

    with pytest.raises(ValueError, match="reusable memory contamination"):
        build_memory_influence_record(
            memory,
            run_id="run-target",
            context=MemoryApplicabilityContext(run_id="run-target", domain="tax"),
            contamination_check_ref="quality_evidence/memory_contamination_block.json",
            hidden_suite_ids={"hidden-suite"},
        )


def test_memory_influence_ref_cannot_satisfy_claim_registry_evidence_slot() -> None:
    registry = normalize_runtime_claim_registry(
        {
            "schema_version": "policyos.runtime.claim_registry.v1",
            "claims": [
                {
                    "claim_id": "claim-a",
                    "scenario_requirement_refs": ["scenario.req.a"],
                    "data_refs": ["memory-influence:success-memory-a"],
                    "selected_norm_refs": ["norm.a"],
                    "method_output_refs": ["method.a"],
                    "portfolio_refs": ["portfolio.a"],
                    "argument_refs": ["argument.a"],
                    "warrant_refs": ["warrant.a"],
                    "rebuttal_refs": ["rebuttal.a"],
                    "counter_evidence_refs": ["counter.a"],
                    "limitation_refs": ["limitation.a"],
                    "accepted_deficit_refs": ["deficit.a"],
                }
            ],
        }
    )

    issue_codes = {issue["code"] for issue in registry["issues"]}

    assert registry["status"] == "fail"
    assert "memory_influence_ref_not_admissible_as_claim_evidence" in issue_codes


@pytest.mark.integration
def test_retained_memory_contract_consumers_keep_core_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconcile the actual Runtime and Scientist consumers with the shared leaf."""
    host = sys.modules.get("_polisyos_early_host")
    if host is None:
        pytest.skip("requires the selected early authority launcher")

    from polisyos.runtime.quality import confidence_ledger as ledger

    runtime_quality = "polisyos.runtime.quality"
    scientist = "polisyos.scientist.orchestration"
    memory = f"{scientist}.memory"
    core = import_module("polisyos.core.contracts")
    owner = import_module("polisyos.core.contracts.memory_influence")
    legacy = import_module(f"{runtime_quality}.memory_influence")
    quality = import_module(runtime_quality)
    calibration = import_module(f"{runtime_quality}.calibration_ledger")
    claim_registry = import_module(f"{runtime_quality}.claim_registry")
    agent_authority = import_module(f"{runtime_quality}.agent_action_authority")
    scientific_memory = import_module(memory)
    balanced = import_module(f"{memory}.balanced")
    authority = import_module(f"{memory}.authority")
    executor = import_module(f"{scientist}.engine.executor")
    detector = import_module("polisyos.scientist.governance.continuous.detectors.common")
    modules = (
        core,
        owner,
        legacy,
        calibration,
        claim_registry,
        agent_authority,
        scientific_memory,
        balanced,
        authority,
        executor,
        detector,
        import_module(f"{memory}.applicability"),
        import_module(f"{memory}.contracts"),
    )
    private_aliases = ("_ProvenancePayloadError", "_payload_path", "_payload_provenance_values")
    exports = (*owner.__all__, *private_aliases)
    assert len(set(exports)) == 16
    for name in exports:
        expected = getattr(owner, name)
        assert getattr(core, name) is expected and getattr(legacy, name) is expected
        if name in quality.__all__:
            assert getattr(quality, name) is expected
    assert all(core.__all__.count(name) == 1 for name in owner.__all__)

    scientific_names = ("MEMORY_FORBIDDEN_CURRENT_USES", "MEMORY_FUTURE_AUTHORITY_USES")
    calibration_names = (
        "CLAIM_EVIDENCE_SLOT_KEYS",
        "_ProvenancePayloadError",
        "_payload_provenance_values",
    )
    for module, names in ((calibration, calibration_names), (scientific_memory, scientific_names)):
        for name in names:
            assert getattr(module, name) is getattr(owner, name)
    success = _success_memory()
    context = detector.balanced_memory_context([success], scope={"domain": "tax"})
    assert context["applicable_memory_ids"] == [success.memory_id]
    assert context["authority_boundary"] == {
        "authoritative_for": list(owner.MEMORY_FUTURE_AUTHORITY_USES),
        "may_not_use_for": list(owner.MEMORY_FORBIDDEN_CURRENT_USES),
        "current_run_evidence_effect": "none",
        "claim_evidence_admissible": False,
    }

    host.handoff_if_ready()
    root = ledger._loaded_policy_engine_root()
    measured = ledger._IntegrityAnalysisContext()
    recorded = ledger._n5_locked_optional_imports(root, measured)
    assert recorded is not None
    closure = tuple(
        (module.__name__, Path(module.__file__).relative_to(root).as_posix()) for module in modules
    )

    def project(
        references: list[ledger._FacadeRuntimeBindingReference] | None = None,
    ) -> tuple[str, tuple[tuple[str, str], ...]]:
        token = ledger._ACTIVE_INTEGRITY_ANALYSIS.set(measured)
        try:
            return ledger._source_facade_runtime_projection(
                root,
                closure,
                runtime_binding_references=references,
                n5_recorded_optional_imports=recorded,
            )
        finally:
            ledger._ACTIVE_INTEGRITY_ANALYSIS.reset(token)

    references: list[ledger._FacadeRuntimeBindingReference] = []
    first = project(references)
    selected = {
        (ref[7], ref[8], ref[10], ref[11])
        for ref in references
        if ref[3] == owner.__name__ and ref[5] in exports and ref[6] is getattr(owner, ref[5])
    }
    for module, names in (
        (legacy, exports),
        (calibration, calibration_names),
        (scientific_memory, scientific_names),
        (balanced, scientific_names),
        (
            authority,
            (
                *scientific_names,
                "MEMORY_INFLUENCE_RECORD_KIND",
                "MemoryInfluenceRecord",
                "assert_memory_influence_not_claim_evidence",
                "build_memory_influence_record",
            ),
        ),
        (
            executor,
            (
                "MEMORY_INFLUENCE_RECORD_KIND",
                "MemoryInfluenceRecord",
                "assert_memory_influence_not_claim_evidence",
            ),
        ),
    ):
        assert {(module.__name__, name, "module", "<module>") for name in names} <= selected
    assert {
        (detector.__name__, name, "function_local", "balanced_memory_context")
        for name in scientific_names
    } <= selected
    for module in (claim_registry, agent_authority):
        assert any(
            ref[3] == legacy.__name__
            and ref[6] is legacy.memory_influence_claim_evidence_issues
            and ref[7] == module.__name__
            and ref[8] == "memory_influence_claim_evidence_issues"
            for ref in references
        )

    assert any(
        ref[3] == authority.__name__
        and ref[5] == "_memory_influence_artifact_schema"
        and ref[6] is authority._memory_influence_artifact_schema
        and ref[7] == executor.__name__
        and ref[8] == "_memory_influence_artifact_schema"
        and ref[10] == "module"
        for ref in references
    )

    equivalent_tuple = tuple(iter(owner.CLAIM_EVIDENCE_SLOT_KEYS))
    assert equivalent_tuple == owner.CLAIM_EVIDENCE_SLOT_KEYS
    assert equivalent_tuple is not owner.CLAIM_EVIDENCE_SLOT_KEYS
    with monkeypatch.context() as mutation:
        mutation.setattr(calibration, "CLAIM_EVIDENCE_SLOT_KEYS", equivalent_tuple)
        with pytest.raises(
            ledger.ConfidenceLedgerError,
            match=r"cached source facade binding differs: .*calibration_ledger\.CLAIM_EVIDENCE_SLOT_KEYS",
        ):
            project()
    assert project() == first
