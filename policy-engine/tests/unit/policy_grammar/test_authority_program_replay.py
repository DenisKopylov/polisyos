"""Check versioned authority narrowing without rewriting historical program bodies."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path

import pytest

from polisyos.core.artifacts import FileSystemCAS
from polisyos.ir import PolicyProgram, PolicyProgramPart
from polisyos.ir.governance import InterventionSpec, PolicySpec, ScheduleSpec, SelectorPredicate
from polisyos.policy_grammar import (
    PolicyGrammarCompiler,
    PolicyGrammarConceptSpineRefs,
    PolicyGrammarConsumerError,
    PolicyGrammarIntent,
    UniversalAuthorityProfile,
    assert_authority_slot_eligible,
    load_universal_policy_design_case,
    persist_universal_policy_design_case,
)
from polisyos.policy_grammar._impl.compiler import (
    _PROGRAM_MANIFEST_KIND,
    _PROGRAM_SCHEMA_VERSION,
    _persist_program_json,
    _program_manifest_inputs,
    _program_part_intent,
)
from polisyos.policy_grammar._impl.schema import PolicyProgramPartArtifact


def _digest(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def test_synthetic_legacy_scalar_keeps_bytes_but_has_no_protected_grant(tmp_path: Path) -> None:
    intent = PolicyGrammarIntent(
        intent_id="old_scalar",
        text="Create a national concessional credit programme for MSMEs in 2026.",
    )
    refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://scope",
        jurisdiction_spine_ref="jurisdiction-spine://scope",
        canonical_concept_refs=("concept://scope",),
    )
    safe_profile = UniversalAuthorityProfile(
        profile_id="requested", authority_type="federal", authoritative_for=("compilation_facets",)
    )
    old_profile = safe_profile.model_copy(
        update={"authoritative_for": ("compilation_facets", "legal_authority")}
    )
    compiler = PolicyGrammarCompiler()
    base = compiler.compile(intent=intent, authority_profile=safe_profile, concept_spine_refs=refs)
    assert base.schema_version == "policyos.universal_policy_design_case.v1"
    assert base.facets is not None and not base.blockers
    old_id_payload = {
        "intent_id": intent.intent_id,
        "facets": base.facets.model_dump(mode="json"),
        "authority_profile": old_profile.model_dump(mode="json"),
        "concept_spine_refs": refs.model_dump(mode="json"),
    }
    old_hash = hashlib.sha256(json.dumps(old_id_payload, sort_keys=True).encode()).hexdigest()[:16]
    old_id = f"universal-policy-design-case:{intent.intent_id}:{old_hash}"
    old_envelope = base.authority_envelope.model_copy(
        update={"authoritative_for": old_profile.authoritative_for}
    )
    old_case = base.model_copy(
        update={
            "case_id": old_id,
            "authority_profile": old_profile,
            "authority_envelope": old_envelope,
            "audit_surface": base.audit_surface.model_copy(
                update={"case_id": old_id, "authoritative_for": old_envelope.authoritative_for}
            ),
        }
    )
    store = FileSystemCAS(tmp_path / "cas")
    old_ref = persist_universal_policy_design_case(store=store, case=old_case).artifact_ref
    old_bytes = store.get_bytes(old_ref)
    restored = load_universal_policy_design_case(store, old_ref)
    assert store.get_bytes(old_ref) == old_bytes
    assert restored.model_dump(
        mode="json", exclude={"persisted_artifact_ref"}
    ) == old_case.model_dump(mode="json", exclude={"persisted_artifact_ref"})
    with pytest.raises(PolicyGrammarConsumerError, match="compilation-only"):
        assert_authority_slot_eligible(restored, "legal_authority")
    replacement = compiler.compile(
        intent=intent, authority_profile=old_profile, concept_spine_refs=refs
    )
    assert replacement.schema_version == "policyos.universal_policy_design_case.v2"
    assert replacement.case_id != old_id
    assert "legal_authority" not in replacement.audit_surface.authoritative_for


def test_synthetic_legacy_program_reopens_exact_bytes_without_promoting_authority(
    tmp_path: Path,
) -> None:
    action = InterventionSpec(
        intervention_id="service",
        kind="service",
        target=SelectorPredicate(field="population", operator="==", value="children"),
        schedule=ScheduleSpec(start_step=0, duration_steps=12),
        params={"budget": Decimal("10")},
        target_population_type="children",
        target_region_ids=["national"],
    )
    part = PolicyProgramPart(
        part_id="part", policy=PolicySpec(policy_id="policy", interventions=[action])
    )
    program = PolicyProgram(
        program_id="program",
        version_tag="1",
        source_ref="user:declared",
        expected_part_ids=("part",),
        parts=(part,),
    )
    profile = UniversalAuthorityProfile(
        profile_id="requested",
        authority_type="federal",
        authoritative_for=("compilation_facets", "legal_authority"),
    )
    refs = PolicyGrammarConceptSpineRefs(
        concept_spine_ref="concept-spine://scope",
        jurisdiction_spine_ref="jurisdiction-spine://scope",
        canonical_concept_refs=("concept://scope",),
    )
    store = FileSystemCAS(tmp_path / "cas")
    compiler = PolicyGrammarCompiler()
    current = compiler.compile_and_persist_program(
        store=store, program=program, authority_profile=profile, concept_spine_refs=refs
    )
    assert current.manifest.schema_version == "policyos.policy_program_grammar.v2"
    current_case = (
        compiler.read_program(store=store, artifact_ref=current.artifact_ref).parts[0].case
    )
    assert "legal_authority" not in current_case.audit_surface.authoritative_for

    # Assemble a synthetic historical v1 body with the previous identity and
    # envelope rules, independently of the compatibility reader.
    intent = _program_part_intent(
        program=program,
        part=part,
        digest=current.manifest.program_sha256,
        mechanism_registry=None,
        registry_digest=None,
    )
    old_blockers = tuple(
        item
        for item in current_case.blockers
        if item.code != "policy_grammar_protected_authority_not_established"
    )
    source_digest = _digest(intent.model_dump(mode="json"))
    identity: dict[str, object] = {
        "source_intent_sha256": source_digest,
        "components": [item.model_dump(mode="json") for item in current_case.components],
        "blockers": [item.model_dump(mode="json") for item in old_blockers],
        "authority_profile": profile.model_dump(mode="json"),
        "concept_spine_refs": refs.model_dump(mode="json"),
    }
    if current_case.facets is not None:
        identity["facets"] = current_case.facets.model_dump(mode="json")
    old_case_id = f"universal-policy-design-case:{intent.intent_id}:{_digest(identity)[7:]}"
    old_envelope = current_case.authority_envelope.model_copy(
        update={"authoritative_for": profile.authoritative_for, "may_not_use_for": ()}
    )
    old_case = current_case.model_copy(
        update={
            "case_id": old_case_id,
            "source_intent_sha256": source_digest,
            "blockers": old_blockers,
            "authority_envelope": old_envelope,
            "audit_surface": current_case.audit_surface.model_copy(
                update={
                    "case_id": old_case_id,
                    "authoritative_for": old_envelope.authoritative_for,
                    "may_not_use_for": old_envelope.may_not_use_for,
                    "blocker_codes": tuple(item.code for item in old_blockers),
                }
            ),
        }
    )
    old_case_ref = persist_universal_policy_design_case(
        store=store, case=old_case, return_selected_profile=True
    ).artifact_ref
    old_manifest = current.manifest.model_copy(
        update={
            "schema_version": _PROGRAM_SCHEMA_VERSION,
            "parts": (PolicyProgramPartArtifact(part_id="part", case_ref=old_case_ref),),
        }
    )
    old_ref = _persist_program_json(
        store,
        old_manifest.model_dump(mode="json"),
        _PROGRAM_MANIFEST_KIND,
        _PROGRAM_SCHEMA_VERSION,
        inputs=_program_manifest_inputs(old_manifest),
    )
    before = store.get_bytes(old_case_ref)
    historical = compiler.read_program(store=store, artifact_ref=old_ref)
    assert store.get_bytes(old_case_ref) == before
    assert historical.parts[0].case.case_id == old_case_id
    assert historical.parts[0].historical_authority_status == "not_established"
    assert "legal_authority" in historical.parts[0].case.audit_surface.authoritative_for
    with pytest.raises(PolicyGrammarConsumerError, match="candidate_unverified"):
        assert_authority_slot_eligible(historical.parts[0].case, "legal_authority")

    # An old unsafe case cannot be substituted into the new rule version.
    forged = current.manifest.model_copy(update={"parts": old_manifest.parts})
    forged_ref = _persist_program_json(
        store,
        forged.model_dump(mode="json"),
        _PROGRAM_MANIFEST_KIND,
        forged.schema_version,
        inputs=_program_manifest_inputs(forged),
    )
    with pytest.raises(ValueError, match="policy_program_grammar_case_mismatch"):
        compiler.read_program(store=store, artifact_ref=forged_ref)
