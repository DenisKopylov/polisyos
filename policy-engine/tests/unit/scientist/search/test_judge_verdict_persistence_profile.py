from __future__ import annotations

from polisyos.core.artifacts.canonical_profile import artifact_ref_for_manifest
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.scientist.methods.search.judge_stack import (
    JudgeVerdict,
    load_judge_verdict,
    persist_judge_verdict,
)


def test_persisted_judge_verdict_returns_the_exact_selected_profile(tmp_path) -> None:
    store = FileSystemCAS(tmp_path / "cas")
    verdict = JudgeVerdict(per_judge={}, composite_decision="reject")

    reference = persist_judge_verdict(store, verdict)

    assert reference.manifest_profile_sha256 is not None
    assert artifact_ref_for_manifest(store.get_manifest(reference)) == reference
    assert load_judge_verdict(store, reference) == verdict
