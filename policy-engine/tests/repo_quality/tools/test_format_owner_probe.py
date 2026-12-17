"""Semantic regression controls for the selected format-owner probe."""

from __future__ import annotations

from pathlib import Path

from tools.quality.validation.format_owner_probe import probe_owners
from tools.quality.validation.format_retirement import probe_examples

PRODUCT_ROOT = Path(__file__).resolve().parents[3]


def test_format_owner_probe_reaches_real_owners_and_consumers() -> None:
    report = probe_owners(PRODUCT_ROOT, examples=probe_examples(PRODUCT_ROOT))

    assert report["profile"] == "source"
    assert report["failures"] == []
    check_ids = {entry["id"] for entry in report["checks"] if entry["passed"]}
    assert {
        "selected_module_origins_and_bytes",
        "dataset_manifest_current_owner_accepts",
        "document_references_accepts_current_owner_target",
        "selected_legacy_migration_reaches_owner_consumer",
        "partial_legacy_conversion_not_admitted",
        "current_aliases_refused_by_owner_and_consumer",
        "required_field_removal_refused",
        "replay_session_current_and_old_fixture_shape",
    } <= check_ids
    assert report["reads"]
    assert any("manifest.py" in read["path"] for read in report["reads"])
    assert any("references.py" in read["path"] for read in report["reads"])
    assert any("replay_store.py" in read["path"] for read in report["reads"])
    assert any("ReplayStore selected CAS bytes/profile" in item for item in report["scope_limits"])


def test_format_owner_probe_detects_consumer_admitting_removed_guard(monkeypatch) -> None:
    from tools.ops_runners.migrations import references

    monkeypatch.setattr(references, "document_references", lambda *args, **kwargs: {})
    report = probe_owners(PRODUCT_ROOT, examples=probe_examples(PRODUCT_ROOT))

    assert "current_aliases_refused_by_owner_and_consumer" in report["failures"]
    failed = {entry["id"]: entry for entry in report["checks"] if not entry["passed"]}
    assert failed["current_aliases_refused_by_owner_and_consumer"]["detail"] == (
        "old spellings cannot enter the current document contract"
    )
