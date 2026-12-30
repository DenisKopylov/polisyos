"""Run-bound admission accounting, independent of candidate exploration."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from polisyos.runtime.quality.grounding_bind import (
    GroundingBindGate,
    GroundingDecisionCertificate,
    GroundingRunBudget,
    resolve_grounding_decision_promotability,
)
from polisyos.runtime.quality.grounding_relation import GroundingRelationEngine
from tests.unit.runtime.quality.test_grounding_bind import (
    _false_analog_probe,
    _pure_synonym_probe,
    _reference,
    _tax_atom,
    _with_contested_edge,
)


def test_refused_candidate_does_not_spend_any_admission_budget() -> None:
    """Cold-start refusal exercises a candidate without an authority admission."""
    reference = _reference()
    engine = GroundingRelationEngine(reference)
    candidate = engine.certificate_for(_pure_synonym_probe(engine), proposal_id="free-candidate")
    result = GroundingBindGate(reference).certificate_for(candidate)
    assert result.decision == "abstain"
    assert result.production_promotable is False
    assert result.risk_ledger.total_spend == 0.0


def test_unconfirmed_support_cannot_charge_before_confirmed_singleton(tmp_path: Path) -> None:
    """Only a singleton with confirmed scoped support can enter run admission."""
    reference = _reference(include_legal_associations=False)
    engine = GroundingRelationEngine(reference)
    candidate = engine.certificate_for(_pure_synonym_probe(engine), proposal_id="support-gate")
    tax_atom = _tax_atom(engine)
    contested_reference = _with_contested_edge(reference, tax_atom.edge_scope[0])
    budget = GroundingRunBudget.for_contract_testing(tmp_path, run_id="support-gate-run")

    # Isolate the live scoped-support predicate; other tests keep replay and epoch checks on.
    denied_gate = GroundingBindGate.for_contract_testing(
        contested_reference,
        calibration_seed_anchor=True,
        disable_certificate_revalidation=True,
        disable_epoch_binding=True,
        run_budget=budget,
    )
    denied = denied_gate.certificate_for(candidate)

    assert candidate.selected_relation == "exact"
    assert denied.decision == "abstain"
    assert denied.decisive_reason == "robust_singleton_empty"
    assert denied.safe_t.safe_atom_ids == ()
    exact_candidates = [item for item in denied.safe_t.candidates if item.relation == "exact"]
    assert len(exact_candidates) == 1
    assert exact_candidates[0].safe is False
    assert exact_candidates[0].reason == "support_not_confirmed"
    assert exact_candidates[0].support_statuses[tax_atom.edge_scope[0]] == "contested"
    assert exact_candidates[0].support_statuses == {
        key: str(value["status"])
        for key, value in sorted(
            contested_reference.reference_lift(exact_candidates[0].support_edge_scope).items()
        )
    }
    assert denied.risk_ledger.total_spend == 0.0
    assert budget.to_payload()["admission_count"] == 0

    allowed_gate = GroundingBindGate.for_contract_testing(
        reference,
        calibration_seed_anchor=True,
        run_budget=budget,
    )
    allowed = allowed_gate.certificate_for(candidate)

    assert allowed.decision == "bind"
    assert allowed.safe_t.robust_singleton is True
    assert allowed.safe_t.safe_atom_ids == (allowed.bound_atom_id,)
    bound_candidates = [item for item in allowed.safe_t.candidates if item.safe]
    assert len(bound_candidates) == 1
    assert all(status == "confirmed" for status in bound_candidates[0].support_statuses.values())
    assert allowed.run_admission is not None
    assert allowed.run_admission.status == "admitted"
    assert allowed.run_admission.charged_this_attempt == 0.01
    assert allowed.production_promotable is False
    assert budget.to_payload()["admission_count"] == 1


def _exercise(tmp_path: Path):
    # This suite measures structural admission and durable spend. Keep the
    # separate legal-source relation gate out of its exact-support fixture.
    reference = _reference(include_legal_associations=False)
    engine = GroundingRelationEngine(reference)
    good = tuple(
        engine.certificate_for(_pure_synonym_probe(engine), proposal_id=f"good-{i}")
        for i in range(6)
    )
    bad = engine.certificate_for(_false_analog_probe(), proposal_id="mismatch")
    budget = GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run")
    gate = GroundingBindGate.for_contract_testing(
        reference, calibration_seed_anchor=True, run_budget=budget
    )
    return reference, good, bad, budget, gate


def test_only_owner_admissions_charge_and_exhaustion_preserves_candidate(tmp_path: Path) -> None:
    reference, good, bad, budget, gate = _exercise(tmp_path)
    for _ in range(12):
        refused = gate.certificate_for(bad)
        assert refused.decisive_reason == "false_analog_hard_abstain"
        assert refused.risk_ledger.total_spend == 0
        assert refused.admission_strangle.status == "strangled"
        assert refused.admission_strangle.observed_attempt_charge == 0
    for count, candidate in enumerate(good[:4], 1):
        result = gate.certificate_for(candidate)
        assert result.decision == "bind"
        assert result.run_admission.admitted_spend == round(count * 0.01, 12)
        assert result.run_admission.charged_this_attempt == 0.01
        assert result.synthetic is True
        assert result.production_promotable is False
        assert not resolve_grounding_decision_promotability(result, reference).promotable
    repeated = gate.certificate_for(good[0])
    assert repeated.run_admission.charged_this_attempt == 0
    exhausted = gate.certificate_for(good[4])
    assert exhausted.decision == "abstain"
    assert exhausted.decisive_reason == "risk_budget_exhausted_candidate_custody"
    assert exhausted.safe_t.safe_atom_ids
    assert exhausted.run_admission.run_continues is True
    assert exhausted.run_admission.correctness_bound is None
    assert exhausted.run_admission.authority_band == "candidate"
    assert exhausted.risk_ledger.total_spend == 0
    assert budget.to_payload()["admission_count"] == 4


def test_restart_and_missing_head_cannot_reset_spend(tmp_path: Path) -> None:
    reference, good, _, budget, gate = _exercise(tmp_path)
    for candidate in good[:4]:
        assert gate.certificate_for(candidate).decision == "bind"
    (budget._root / "head.json").unlink()
    restarted = GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run")
    gate = GroundingBindGate.for_contract_testing(
        reference, calibration_seed_anchor=True, run_budget=restarted
    )
    assert (
        gate.certificate_for(good[4]).decisive_reason == "risk_budget_exhausted_candidate_custody"
    )
    assert restarted.to_payload()["admitted_spend"] == 0.04


def test_independent_owners_share_one_cap(tmp_path: Path) -> None:
    reference, good, _, _, _ = _exercise(tmp_path)
    owners = tuple(
        GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run") for _ in good
    )

    def admit(index: int):
        gate = GroundingBindGate.for_contract_testing(
            reference, calibration_seed_anchor=True, run_budget=owners[index]
        )
        return gate.certificate_for(good[index])

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = tuple(pool.map(admit, range(len(good))))
    assert sum(row.decision == "bind" for row in outcomes) == 4
    assert sum(row.run_admission.status == "exhausted" for row in outcomes) == 2
    assert all(owner.to_payload()["admitted_spend"] == 0.04 for owner in owners)


def test_crash_after_event_before_head_still_charges(tmp_path: Path, monkeypatch) -> None:
    reference, good, _, budget, gate = _exercise(tmp_path)

    def crash(*_args):
        raise OSError("declared crash after immutable admission")

    monkeypatch.setattr(budget, "_write_head", crash)
    result = gate.certificate_for(good[0])
    assert result.decision == "abstain"
    restarted = GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run")
    assert restarted.to_payload()["admitted_spend"] == 0.01
    gate = GroundingBindGate.for_contract_testing(
        reference, calibration_seed_anchor=True, run_budget=restarted
    )
    assert gate.certificate_for(good[0]).run_admission.charged_this_attempt == 0


def test_corrupt_established_head_is_unknown_never_zero(tmp_path: Path) -> None:
    _, good, _, budget, gate = _exercise(tmp_path)
    assert gate.certificate_for(good[0]).decision == "bind"
    (budget._root / "head.json").write_text("unreadable")
    assert budget.to_payload()["admitted_spend"] is None
    assert gate.certificate_for(good[1]).decisive_reason == "durable_run_budget_unavailable"


def test_new_admission_event_has_core_profile_and_replays_without_reset(tmp_path: Path) -> None:
    """A newly written event is Core-profiled and remains visible to replay."""
    from polisyos.core import canon
    from polisyos.core.artifacts import CanonInfo

    _, good, _, budget, gate = _exercise(tmp_path)
    result = gate.certificate_for(good[0])

    assert result.decision == "bind"
    event_ref = result.run_admission.event_ref
    assert event_ref is not None
    manifest = budget._store.get_manifest(event_ref)
    expected_canon = CanonInfo.from_spec(
        canon.CanonSpec(forbid_floats=False, exclude_none=False, ensure_ascii=True)
    )
    assert manifest.kind == "runtime.grounding_risk_admission"
    assert manifest.media_type == "application/json"
    assert manifest.artifact_schema.name == "policyos.runtime.grounding_risk_admission.v1"
    assert manifest.artifact_schema.version == "1.0"
    assert manifest.canon == expected_canon

    replay = budget.to_payload()
    assert replay["status"] == "current"
    assert replay["admission_count"] == 1
    assert replay["admitted_spend"] == 0.01


def test_admission_snapshot_reopens_exact_custody_binding(tmp_path: Path) -> None:
    """Read the immutable event committed by the custody owner in a test namespace."""
    from polisyos.pdc import gy_content_hash

    budget = GroundingRunBudget.for_contract_testing(tmp_path, run_id="selected-mechanical-run")
    evidence = {
        "cg1_content_hash": gy_content_hash("cg1"),
        "reference_hash": gy_content_hash("reference"),
        "bound_atom_id": "admitted-atom",
        "calibration_anchor_hash": gy_content_hash("calibration"),
    }
    receipt = budget._admit(**evidence, synthetic=True)
    assert receipt.status == "admitted" and receipt.event_ref is not None
    assert receipt.authority_band == "candidate"

    current = budget.read_admission_snapshot()
    assert current.status == "current" and current.synthetic
    (binding,) = current.bindings
    assert binding.model_dump() == {
        "event_ref": receipt.event_ref,
        "binding_key": receipt.binding_key,
        **evidence,
    }
    assert budget._root is not None
    (budget._root / "head.json").write_text("unreadable")
    unavailable = budget.read_admission_snapshot()
    assert unavailable.status == "unavailable" and unavailable.bindings is None


def test_existing_admission_snapshot_does_not_reinitialize_missing_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.runtime.quality import grounding_risk

    deployment = tmp_path / "deployment"
    owner_module = deployment / "src/polisyos/runtime/quality/grounding_risk.py"
    monkeypatch.setattr(grounding_risk, "__file__", str(owner_module))
    run_id = "selected-ordinary-run"
    missing = GroundingRunBudget.read_existing_admission_snapshot(deployment, run_id=run_id)
    assert missing.status == "unavailable" and missing.bindings is None
    assert not deployment.exists()

    budget = GroundingRunBudget.from_repo(deployment, run_id=run_id)
    assert budget._root is not None
    current = budget.read_admission_snapshot()
    assert current.status == "current" and current.bindings == () and not current.synthetic
    assert GroundingRunBudget.read_existing_admission_snapshot(deployment, run_id=run_id) == current

    preserved = budget._root.rename(tmp_path / "preserved-run")
    lost = budget.read_admission_snapshot()
    assert lost.status == "unavailable" and lost.bindings is None
    missing = GroundingRunBudget.read_existing_admission_snapshot(deployment, run_id=run_id)
    assert missing.status == "unavailable" and missing.bindings is None
    assert not budget._root.exists() and preserved.is_dir()
    budget._root.symlink_to(preserved, target_is_directory=True)
    alias = GroundingRunBudget.read_existing_admission_snapshot(deployment, run_id=run_id)
    assert alias.status == "unavailable" and alias.bindings is None


@pytest.mark.parametrize(
    ("kind", "media_type", "schema_name", "schema_version"),
    [
        (
            "runtime.other_admission",
            "application/json",
            "policyos.runtime.grounding_risk_admission.v1",
            "1.0",
        ),
        (
            "runtime.grounding_risk_admission",
            "text/plain",
            "policyos.runtime.grounding_risk_admission.v1",
            "1.0",
        ),
        (
            "runtime.grounding_risk_admission",
            "application/json",
            "policyos.runtime.other_admission.v1",
            "1.0",
        ),
        (
            "runtime.grounding_risk_admission",
            "application/json",
            "policyos.runtime.grounding_risk_admission.v1",
            "2.0",
        ),
    ],
)
def test_replay_rejects_same_event_bytes_under_a_foreign_owner_profile(
    tmp_path: Path,
    kind: str,
    media_type: str,
    schema_name: str,
    schema_version: str,
) -> None:
    """Typed payload validity cannot substitute for the exact producer ABI."""
    from polisyos.core.artifacts import (
        ArtifactWriteOptions,
        FileSystemCAS,
        SchemaInfo,
        validate_core_model_json_artifact,
    )
    from polisyos.runtime.quality import grounding_risk

    _, good, _, source_budget, gate = _exercise(tmp_path / "source")
    admitted = gate.certificate_for(good[0])
    assert admitted.decision == "bind"
    event_ref = admitted.run_admission.event_ref
    assert event_ref is not None
    event_bytes = source_budget._store.get_bytes(event_ref)
    source_manifest = source_budget._store.get_manifest(event_ref)
    assert source_manifest.canon is not None

    forged_store = FileSystemCAS(tmp_path / "forged-cas")
    forged_ref = forged_store.put_bytes(
        event_bytes,
        ArtifactWriteOptions(
            kind=kind,
            media_type=media_type,
            schema=SchemaInfo(name=schema_name, version=schema_version),
            producer=source_manifest.producer,
            canon=source_manifest.canon,
        ),
    )
    assert str(forged_ref.artifact_id) == event_ref
    assert forged_store.get_bytes(forged_ref) == event_bytes
    # The generic typed decoder accepts these bytes. Only owner-profile admission
    # distinguishes a valid event from a counterfeit manifest around it.
    decoded = validate_core_model_json_artifact(
        grounding_risk._AdmissionEvent,
        forged_store,
        forged_ref.artifact_id,
    )
    assert decoded.run_id == "one-run"

    replay = GroundingRunBudget.for_contract_testing(tmp_path / "replay", run_id="one-run")
    replay._store = forged_store
    report = replay.to_payload()
    assert report["status"] == "unavailable"
    assert report["admitted_spend"] is None
    assert report["admission_count"] is None


def test_replay_owner_check_removal_control_keeps_event_bytes_and_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing owner admission makes the unchanged wrong-media event count."""
    from types import SimpleNamespace

    from polisyos.core.artifacts import (
        ArtifactWriteOptions,
        FileSystemCAS,
        SchemaInfo,
        validate_core_model_json_artifact,
    )
    from polisyos.runtime.quality import grounding_risk

    _, good, _, source_budget, gate = _exercise(tmp_path / "source")
    admitted = gate.certificate_for(good[0])
    assert admitted.decision == "bind"
    event_ref = admitted.run_admission.event_ref
    assert event_ref is not None
    event_bytes = source_budget._store.get_bytes(event_ref)
    source_manifest = source_budget._store.get_manifest(event_ref)
    forged_store = FileSystemCAS(tmp_path / "forged-cas")
    forged_ref = forged_store.put_bytes(
        event_bytes,
        ArtifactWriteOptions(
            kind="runtime.grounding_risk_admission",
            media_type="text/plain",
            schema=SchemaInfo(
                name="policyos.runtime.grounding_risk_admission.v1",
                version="1.0",
            ),
            producer=source_manifest.producer,
            canon=source_manifest.canon,
        ),
    )
    assert str(forged_ref.artifact_id) == event_ref
    replay = GroundingRunBudget.for_contract_testing(tmp_path / "replay", run_id="one-run")
    replay._store = forged_store
    assert replay.to_payload()["status"] == "unavailable"

    def generic_typed_read(model, store, selector, *, expected_owner, **kwargs):
        del expected_owner
        return SimpleNamespace(
            value=validate_core_model_json_artifact(model, store, selector, **kwargs)
        )

    with monkeypatch.context() as removed_owner_gate:
        removed_owner_gate.setattr(
            grounding_risk.artifacts,
            "validate_owned_core_model_json_artifact",
            generic_typed_read,
        )
        bypassed = replay.to_payload()
    assert bypassed["status"] == "current"
    assert bypassed["admission_count"] == 1


def test_synthetic_production_refusal_is_not_an_absent_calibration_mask() -> None:
    # Isolate synthetic ancestry from the independently tested legal-source gate.
    reference = _reference(include_legal_associations=False)
    reference = replace(
        reference,
        essential_edges={
            key: replace(
                edge, provenance={**edge.provenance, "synthetic": True}
            ).with_content_hash()
            for key, edge in reference.essential_edges.items()
        },
    )
    engine = GroundingRelationEngine(reference)
    candidate = engine.certificate_for(_pure_synonym_probe(engine), proposal_id="marked-input")
    result = GroundingBindGate(reference).certificate_for(candidate)
    assert result.synthetic is True
    assert result.decisive_reason == "synthetic_input_candidate_only"
    assert resolve_grounding_decision_promotability(result, reference).reason == (
        "synthetic_input_cannot_grant_authority"
    )


def test_existing_v1_records_stay_readable_without_claiming_run_accounting() -> None:
    """Replay every recorded CG2-v1 body without adding current-version fields."""
    repository_root = Path(__file__).resolve().parents[4]
    historical_sources = (
        (
            repository_root / "docs/superpowers/journals/gy-phase5-evidence/pr1/"
            "promotion-comparison-complete-observation.json",
            "7d8da6840453491a3194a8830ca4a5f732324b42e8511a731450c086b82eb979",
            8,
        ),
        (
            repository_root / "tests/repo_quality/tools/fixtures/"
            "layer3_gy_promotion_contract_credal_v1.json",
            "4825fd7adac74ef35a351d023dbd0069952b602b26b1c124c7795ef696f1a59a",
            2,
        ),
    )
    schema = "policyos.runtime.grounding_decision_certificate.v1"
    expected_content_hash = (
        "sha256:ead440ec743262d1262cc24a0698a1966ef0fc2d90b23d503dbaa41da308e69a"
    )
    records = []
    independently_found = []

    for source, expected_file_hash, expected_count in historical_sources:
        raw = source.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == expected_file_hash, source
        payload = json.loads(raw)
        source_records = []
        pending = [payload]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if value.get("schema_version") == schema:
                    source_records.append(value)
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
        assert len(source_records) == expected_count, source
        records.extend(source_records)

        json.loads(
            raw,
            object_hook=lambda row: independently_found.append(row)
            if row.get("schema_version") == schema
            else row,
        )

    assert len(records) == 10
    assert {record["content_hash"] for record in records} == {expected_content_hash}
    assert {record["content_hash"] for record in independently_found} == {
        record["content_hash"] for record in records
    }
    for record in records:
        decoded = GroundingDecisionCertificate.model_validate(record)
        assert decoded.content_hash == expected_content_hash
        assert decoded.run_admission is None
        # Exact projection equality keeps v1 bytes free of fields introduced later.
        assert decoded.model_dump(mode="json") == record
        assert TypeAdapter(dict[str, GroundingDecisionCertificate]).dump_python(
            {"historical": decoded}, mode="json"
        ) == {"historical": record}


def test_preemptive_cap_removal_is_detected(tmp_path: Path, monkeypatch) -> None:
    from polisyos.runtime.quality import grounding_risk

    monkeypatch.setattr(grounding_risk, "_budget_has_capacity", lambda _count: True)
    with pytest.raises(AssertionError):
        test_only_owner_admissions_charge_and_exhaustion_preserves_candidate(tmp_path)


def test_admission_event_cannot_be_transplanted_to_a_different_binding(tmp_path: Path) -> None:
    _, good, _, budget, gate = _exercise(tmp_path)
    admitted = gate.certificate_for(good[0])
    fields = {
        "cg1_content_hash": admitted.cg1_content_hash,
        "reference_hash": admitted.reference_hash,
        "bound_atom_id": admitted.bound_atom_id,
        "calibration_anchor_hash": admitted.calibration.owned_anchor_content_hash,
    }
    assert budget.binding_evidence_matches(admitted.run_admission, **fields)
    assert not budget.contains(admitted.run_admission, **fields)
    for key in fields:
        swapped = {**fields, key: "present-but-different-owner-input"}
        assert not budget.binding_evidence_matches(admitted.run_admission, **swapped), key


def test_unsupported_lock_platform_preserves_candidate_custody(tmp_path: Path, monkeypatch) -> None:
    from polisyos.runtime.quality import grounding_risk

    _, good, _, budget, gate = _exercise(tmp_path)
    monkeypatch.setattr(grounding_risk, "_fcntl", None)
    result = gate.certificate_for(good[0])
    assert result.decisive_reason == "durable_run_budget_unavailable"
    assert result.run_admission.run_continues
    assert budget.to_payload()["admitted_spend"] is None


def test_unopenable_run_state_is_candidate_custody_not_a_run_error(tmp_path: Path) -> None:
    (tmp_path / "synthetic").write_text('{"synthetic": true, "kind": "directory_collision"}')
    budget = GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run")
    assert budget.to_payload()["status"] == "unavailable"
    assert budget.to_payload()["admitted_spend"] is None


def test_omitted_cas_case_is_ambiguous_not_a_zero_balance(tmp_path: Path) -> None:
    budget = GroundingRunBudget.for_contract_testing(tmp_path, run_id="one-run")
    (budget._store.base / "malformed.manifest.json").write_text('{"synthetic": true}')
    assert budget.to_payload()["status"] == "unavailable"
    assert budget.to_payload()["admitted_spend"] is None


def test_governed_resolver_recomputes_synthetic_ancestry_despite_false_flag() -> None:
    from polisyos.pdc import gy_content_hash
    from polisyos.runtime.quality.grounding_bind import recompute_grounding_decision_content_hash

    source = _reference(include_legal_associations=False)
    edges = {
        key: replace(edge, provenance={**edge.provenance, "synthetic": True}).with_content_hash()
        for key, edge in source.essential_edges.items()
    }
    reference = replace(
        source,
        essential_edges=edges,
        reference_hash=gy_content_hash([edge.to_payload() for edge in edges.values()]),
    )
    engine = GroundingRelationEngine(reference)
    cg1 = engine.certificate_for(_pure_synonym_probe(engine), proposal_id="synthetic-ancestry")
    original = GroundingBindGate(reference).certificate_for(cg1)
    payload = original.model_dump(mode="json")
    payload["synthetic"] = False  # Deliberately dishonest claim; actual source stays marked.
    payload["run_admission"]["synthetic"] = False
    payload["admission_strangle"]["synthetic"] = False
    payload["content_hash"] = recompute_grounding_decision_content_hash(payload)
    payload["certificate_id"] = f"cg2_cert_{payload['content_hash'].removeprefix('sha256:')[:16]}"
    dishonest = GroundingDecisionCertificate.model_validate(payload)
    resolution = resolve_grounding_decision_promotability(dishonest, reference)
    assert resolution.promotable is False
    assert resolution.reason == "synthetic_input_cannot_grant_authority"
