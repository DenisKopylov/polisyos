"""Read a frame split into content-bound parts through the real loader."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from polisyos.core.artifacts import FileSystemCAS, PutOptions, ensure_ir_artifact_store
from polisyos.ir.governance.problem_frame import (
    ProblemFrame,
    ProblemFrameCapacity,
    problem_frame_capacity_scope,
)
from polisyos.ir.trinity import TrinityBundle
from polisyos.ir.trinity.loaders import (
    TrinityLoadError,
    load_problem_frame_parts,
    load_trinity_bundle,
    load_trinity_bundle_artifact,
    persist_trinity_bundle_artifact,
)
from polisyos.scientist.cross_graph.compiler import (
    CrossGraphEvidenceCompiler,
    CrossGraphEvidenceConfig,
    extract_evidence_needs,
)
from polisyos.scientist.cross_graph.feedback import _assessment_terms


def _ref(raw: bytes) -> str:
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _parts() -> tuple[dict[str, object], dict[str, bytes], ProblemFrameCapacity]:
    profile = ProblemFrameCapacity(
        profile_id="test_parts",
        version="1",
        max_objectives=21,
        max_kpis=31,
        max_success_criteria=21,
        max_hard_constraints=51,
        max_normative_constraint_refs=51,
        max_stakeholders=101,
    )
    collections = {
        "objectives": [
            {
                "objective_id": f"o{i}",
                "metric_id": f"m{i}",
                "direction": "maximize",
                "kpi_refs": [f"k{i}"],
            }
            for i in range(21)
        ],
        "kpis": [
            {"kpi_id": f"k{i}", "metric_id": f"m{i}", "direction": "maximize"} for i in range(31)
        ],
        "success_criteria": [
            {"criterion_id": f"sc{i}", "kpi_id": f"k{i}", "operator": ">=", "threshold": "1"}
            for i in range(21)
        ],
        "hard_constraints": [{"constraint_id": f"c{i}", "value": i} for i in range(51)],
        "soft_constraints": [],
        "stakeholders": [{"stakeholder_id": f"s{i}", "entity_type": "agent"} for i in range(101)],
    }
    parts: dict[str, bytes] = {}
    refs = []
    for index, (start, stop) in enumerate(((0, 20), (20, 60), (60, 200))):
        part = {
            "schema_version": "1.0",
            "problem_id": "case",
            "part_id": f"p{index}",
            **{key: value[start:stop] for key, value in collections.items()},
        }
        raw = _json(part)
        ref = _ref(raw)
        parts[ref] = raw
        refs.append({"part_id": f"p{index}", "content_ref": ref, "bytes": len(raw)})
    manifest = {
        "schema_version": "1.0",
        "problem_id": "case",
        "domain": "custom",
        "domain_identity": {"namespace": "municipality", "name": "services", "revision": "1"},
        "capacity_profile": profile.model_dump(mode="json"),
        "expected_counts": {key: len(value) for key, value in collections.items()},
        "parts": refs,
    }
    return manifest, parts, profile


def _read(
    manifest: dict[str, object], parts: dict[str, bytes], profile: ProblemFrameCapacity
) -> ProblemFrame:
    raw = _json(manifest)
    return load_problem_frame_parts(
        raw,
        manifest_ref=_ref(raw),
        open_part=lambda ref: io.BytesIO(parts[ref]),
        capacity=profile,
        max_manifest_bytes=100_000,
        max_part_bytes=100_000,
        max_total_bytes=300_000,
        max_parts=3,
    )


def test_parts_reach_the_real_evidence_consumer_with_the_late_constraint() -> None:
    manifest, parts, profile = _parts()
    frame = _read(manifest, parts, profile)
    assert frame.assembly_manifest_ref == _ref(_json(manifest))
    assert [
        len(frame.objectives),
        len(frame.kpis),
        len(frame.success_criteria),
        len(frame.hard_constraints),
        len(frame.stakeholders),
    ] == [21, 31, 21, 51, 101]
    bundle_data = {
        "schema_version": "1.0",
        "problem_frame": frame.model_dump(mode="json"),
        "policy_spec": {"policy_id": "policy"},
        "model_spec": {"model_id": "world", "data_snapshot_ref": "sha256:" + "0" * 64},
    }
    context = {"problem_frame_capacity": profile}
    bundle = load_trinity_bundle(bundle_data, validation_context=context)
    assert isinstance(bundle, TrinityBundle)
    needs = extract_evidence_needs(bundle, problem_frame_capacity=profile)
    assert any(need.constraint_id == "c50" for need in needs)
    assert all(frame.domain_identity.candidate_ref() in need.labels for need in needs)
    assert all(need.policy_domain is None for need in needs)
    assert all(
        need.policy_domain == "education"
        for need in extract_evidence_needs(
            bundle, policy_domain="education", problem_frame_capacity=profile
        )
    )
    assert all("problem-frame-coverage:manifest_declared" in need.labels for need in needs)
    terms = _assessment_terms(SimpleNamespace(need=needs[0]))
    assert frame.domain_identity.candidate_ref() not in terms
    assert (
        len([need for need in needs if need.source_path.startswith("problem_frame.objectives[")])
        == 21
    )
    with pytest.raises(ValidationError):
        load_trinity_bundle(bundle_data)
    with pytest.raises(ValidationError, match="not authorized"):
        extract_evidence_needs(bundle)
    with pytest.raises(ValidationError, match="not authorized"):
        CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig()).compile(bundle)
    with (
        problem_frame_capacity_scope(ProblemFrameCapacity(profile_id="narrow", version="1")),
        pytest.raises(ValueError, match="cannot expand"),
    ):
        extract_evidence_needs(bundle, problem_frame_capacity=profile)


def test_scoped_domains_never_share_evidence_need_identity() -> None:
    manifest, parts, profile = _parts()
    first = _read(manifest, parts, profile)
    other_identity = {"namespace": "national", "name": "services", "revision": "1"}
    second = _read({**manifest, "domain_identity": other_identity}, parts, profile)

    def needs(frame: ProblemFrame) -> list[str]:
        payload = {
            "schema_version": "1.0",
            "problem_frame": frame.model_dump(mode="json"),
            "policy_spec": {"policy_id": "policy"},
            "model_spec": {"model_id": "world", "data_snapshot_ref": "sha256:" + "0" * 64},
        }
        bundle = load_trinity_bundle(
            payload, validation_context={"problem_frame_capacity": profile}
        )
        return [
            need.need_id for need in extract_evidence_needs(bundle, problem_frame_capacity=profile)
        ]

    assert set(needs(first)).isdisjoint(needs(second))
    assert first.domain.value == second.domain.value == "custom"


def test_manifest_declaration_cannot_make_empty_evidence_summary_complete() -> None:
    profile = ProblemFrameCapacity(profile_id="small", version="1")
    payload = {
        "schema_version": "1.0",
        "problem_frame": {
            "schema_version": "1.1",
            "problem_id": "case",
            "domain": "custom",
            "capacity_profile": profile.model_dump(mode="json"),
            "assembly_manifest_ref": "sha256:" + "1" * 64,
            "assembly_coverage": "manifest_declared",
        },
        "policy_spec": {"policy_id": "policy"},
        "model_spec": {"model_id": "world", "data_snapshot_ref": "sha256:" + "0" * 64},
    }
    bundle = load_trinity_bundle(payload, validation_context={"problem_frame_capacity": profile})
    report = CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig()).compile(
        bundle, problem_frame_capacity=profile
    )
    assert report.summary.total_needs == 0
    assert report.summary.status == "warning"
    assert any(
        item.code == "cross_graph.problem_frame.source_completeness_not_established"
        for item in report.diagnostics
    )
    payload["problem_frame"]["objectives"] = [
        {"objective_id": "goal", "metric_id": "m", "direction": "maximize"}
    ]
    bundle = load_trinity_bundle(payload, validation_context={"problem_frame_capacity": profile})
    report = CrossGraphEvidenceCompiler(CrossGraphEvidenceConfig()).compile(
        bundle, problem_frame_capacity=profile
    )
    assert report.needs[0].need.need_id in report.summary.blocking_need_ids
    assert "problem_frame_source_completeness_not_established" in report.needs[0].blocking_reasons


def test_parts_can_be_read_from_persisted_content_addressed_storage(tmp_path: Path) -> None:
    manifest, parts, profile = _parts()
    store = FileSystemCAS(tmp_path / "cas")
    options = PutOptions(kind="test.problem_frame_part", media_type="application/json")
    selected_parts = {}
    selected_manifest_hashes = {}
    for expected, raw in parts.items():
        ref = store.put_bytes(raw, options)
        assert str(ref.artifact_id) == expected
        selected_parts[expected] = ref
        selected_manifest_hashes[expected] = hashlib.sha256(
            store.get_raw_manifest_bytes(ref)
        ).hexdigest()
    manifest_bytes = _json(manifest)
    manifest_ref = store.put_bytes(manifest_bytes, options)
    assert str(manifest_ref.artifact_id) == _ref(manifest_bytes)
    stored_manifest = store.get_bytes(manifest_ref)
    frame = load_problem_frame_parts(
        stored_manifest,
        manifest_ref=str(manifest_ref.artifact_id),
        open_part=lambda ref: store.open_member(
            selected_parts[ref],
            "blob",
            max_manifest_bytes=100_000,
            expected_manifest_sha256=selected_manifest_hashes[ref],
            max_member_bytes=100_000,
        ),
        capacity=profile,
        max_manifest_bytes=100_000,
        max_part_bytes=100_000,
        max_total_bytes=300_000,
        max_parts=3,
    )
    assert frame.hard_constraints[-1].constraint_id == "c50"
    assert frame.assembly_coverage == "manifest_declared"


def test_expanded_bundle_roundtrips_through_owned_artifact_and_exact_profile(
    tmp_path: Path,
) -> None:
    manifest, parts, profile = _parts()
    frame = _read(manifest, parts, profile)
    bundle_data = {
        "schema_version": "1.0",
        "problem_frame": frame.model_dump(mode="json"),
        "policy_spec": {"policy_id": "policy"},
        "model_spec": {"model_id": "world", "data_snapshot_ref": "sha256:" + "0" * 64},
    }
    bundle = load_trinity_bundle(
        bundle_data, validation_context={"problem_frame_capacity": profile}
    )
    store = ensure_ir_artifact_store(FileSystemCAS(tmp_path / "owned-cas"))
    ref = persist_trinity_bundle_artifact(store, bundle, problem_frame_capacity=profile)
    reopened = load_trinity_bundle_artifact(store, ref, problem_frame_capacity=profile)
    assert reopened.problem_frame == frame
    assert reopened.problem_frame.hard_constraints[-1].constraint_id == "c50"
    assert any(
        item.constraint_id == "c50"
        for item in extract_evidence_needs(reopened, problem_frame_capacity=profile)
    )
    with pytest.raises(TrinityLoadError):
        load_trinity_bundle_artifact(store, ref)
    with pytest.raises(TrinityLoadError):
        load_trinity_bundle_artifact(
            store,
            ref,
            problem_frame_capacity=ProblemFrameCapacity(profile_id="other", version="1"),
        )
    with pytest.raises(ValidationError):
        ProblemFrame.model_validate(frame.model_dump(mode="json"))


def test_missing_corrupt_duplicate_and_cross_frame_parts_are_rejected() -> None:
    manifest, parts, profile = _parts()
    refs = manifest["parts"]
    last = refs[-1]
    broken = dict(parts)
    broken[last["content_ref"]] += b" "
    with pytest.raises(TrinityLoadError, match="byte count|content mismatch"):
        _read(manifest, broken, profile)
    missing = dict(parts)
    del missing[last["content_ref"]]
    with pytest.raises((KeyError, TrinityLoadError)):
        _read(manifest, missing, profile)
    duplicate = {**manifest, "parts": [*refs, refs[-1]]}
    with pytest.raises(ValidationError, match="part_id"):
        _read(duplicate, parts, profile)
    wrong = json.loads(parts[last["content_ref"]])
    wrong["problem_id"] = "another"
    raw = _json(wrong)
    wrong_ref = {"part_id": last["part_id"], "content_ref": _ref(raw), "bytes": len(raw)}
    with pytest.raises(TrinityLoadError, match="identity mismatch"):
        _read({**manifest, "parts": [*refs[:-1], wrong_ref]}, {**parts, _ref(raw): raw}, profile)


def test_missing_declared_part_and_cross_part_duplicate_do_not_shrink_frame() -> None:
    manifest, parts, profile = _parts()
    refs = manifest["parts"]
    with pytest.raises(TrinityLoadError, match="incomplete"):
        _read({**manifest, "parts": refs[:-1]}, parts, profile)
    first = json.loads(parts[refs[0]["content_ref"]])
    first["kpis"][0] = first["kpis"][1]
    raw = _json(first)
    replacement = {"part_id": "p0", "content_ref": _ref(raw), "bytes": len(raw)}
    with pytest.raises(ValidationError, match="kpi_id"):
        _read({**manifest, "parts": [replacement, *refs[1:]]}, {**parts, _ref(raw): raw}, profile)


def test_expanded_normative_frame_preserves_all_hard_constraint_refs() -> None:
    manifest, parts, profile = _parts()
    manifest["normative_frame"] = {"hard_constraint_refs": [f"c{i}" for i in range(51)]}
    frame = _read(manifest, parts, profile)
    assert frame.normative_frame is not None
    assert frame.normative_frame.hard_constraint_refs[-1] == "c50"
    manifest["normative_frame"] = {"hard_constraint_refs": ["c_missing"]}
    with pytest.raises(ValidationError, match="unknown hard constraint"):
        _read(manifest, parts, profile)
    manifest["normative_frame"] = {"hard_constraint_refs": ["c0", "c0"]}
    with pytest.raises(ValidationError, match="duplicate refs"):
        _read(manifest, parts, profile)
    manifest["normative_frame"] = {
        "stakeholder_bindings": [
            {
                "binding_id": "b",
                "stakeholder_id": "s0",
                "channel": "simulation_metric",
                "outcome_key": "m",
            }
        ],
        "utility_terms": [{"term_id": "t", "stakeholder_id": "s0", "binding_refs": ["b", "b"]}],
    }
    with pytest.raises(ValidationError, match="duplicate binding refs"):
        _read(manifest, parts, profile)


def test_profiled_manifest_metadata_roundtrips_and_rejects_capacity_excess() -> None:
    manifest, parts, base_profile = _parts()
    profile = base_profile.model_copy(
        update={"max_narrative_chars": 6000, "max_labels": 21, "max_notes": 51}
    )
    manifest.update(
        capacity_profile=profile.model_dump(mode="json"),
        narrative="n" * 5500,
        labels=[f"label-{index}" for index in range(21)],
        notes=[f"note-{index}" for index in range(51)],
    )
    frame = _read(manifest, parts, profile)
    assert frame.narrative == manifest["narrative"]
    assert frame.labels == manifest["labels"]
    assert frame.notes == manifest["notes"]

    narrow = profile.model_copy(update={"max_notes": 50})
    narrowed_manifest = {**manifest, "capacity_profile": narrow.model_dump(mode="json")}
    with pytest.raises(ValidationError, match="notes exceeds selected capacity"):
        _read(narrowed_manifest, parts, narrow)


def test_frame_capacity_is_bound_to_trusted_caller_and_budgets_checked_before_opening() -> None:
    manifest, parts, profile = _parts()
    raw = _json(manifest)
    calls: list[str] = []

    def read(ref: str) -> io.BytesIO:
        calls.append(ref)
        return io.BytesIO(parts[ref])

    with pytest.raises(TrinityLoadError, match="part count"):
        load_problem_frame_parts(
            raw,
            manifest_ref=_ref(raw),
            open_part=read,
            capacity=profile,
            max_manifest_bytes=100_000,
            max_part_bytes=100_000,
            max_total_bytes=300_000,
            max_parts=2,
        )
    assert calls == []
    narrow = ProblemFrameCapacity(profile_id="narrow", version="1", max_objectives=1)
    with problem_frame_capacity_scope(narrow), pytest.raises(ValueError, match="cannot expand"):
        load_problem_frame_parts(
            raw,
            manifest_ref=_ref(raw),
            open_part=read,
            capacity=profile,
            max_manifest_bytes=100_000,
            max_part_bytes=100_000,
            max_total_bytes=300_000,
            max_parts=3,
        )
    assert calls == []
    oversize = {**manifest, "expected_counts": {**manifest["expected_counts"], "objectives": 22}}
    oversize_bytes = _json(oversize)
    with pytest.raises(TrinityLoadError, match="declared count exceeds capacity"):
        load_problem_frame_parts(
            oversize_bytes,
            manifest_ref=_ref(oversize_bytes),
            open_part=read,
            capacity=profile,
            max_manifest_bytes=100_000,
            max_part_bytes=100_000,
            max_total_bytes=300_000,
            max_parts=3,
        )
    assert calls == []
    with pytest.raises(TrinityLoadError, match="capacity mismatch"):
        _read(manifest, parts, ProblemFrameCapacity(profile_id="other", version="1"))
    with pytest.raises(TrinityLoadError, match="manifest content mismatch"):
        load_problem_frame_parts(
            raw,
            manifest_ref="sha256:" + "0" * 64,
            open_part=read,
            capacity=profile,
            max_manifest_bytes=100_000,
            max_part_bytes=100_000,
            max_total_bytes=300_000,
            max_parts=3,
        )
