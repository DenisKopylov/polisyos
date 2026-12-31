"""Owner-validation bridge tests for the DS17 confidence risk-spend packet."""

from __future__ import annotations

import copy
import gzip
import hashlib
import json
import shutil
import subprocess
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from polisyos.runtime.http.services import governed_projections as governed_sources
from polisyos.runtime.http.services.confidence_ledger_risk_spend_contracts import (
    ArtifactMissingConfidenceLedgerRiskSpendPacket,
    AvailableConfidenceLedgerRiskSpendPacket,
    InvalidConfidenceLedgerRiskSpendPacket,
    SourceBlockedConfidenceLedgerRiskSpendPacket,
    SourceBlockedReason,
)
from polisyos.runtime.http.services.confidence_ledger_risk_spend_projection import (
    ConfidenceLedgerRiskSpendProjectionService,
    derive_over_spend_allowset,
    validate_over_spend_allowset,
)
from polisyos.runtime.http.services.governed_projections import (
    GovernedProjectionService,
    GuardedProjectionId,
    GuardedProjectionSourceResolution,
    ProjectionAvailability,
    ProjectionId,
    ProjectionSourceIdentity,
    ProjectionSourceValidation,
)
from tools.quality.validation import check_layer3_gy_confidence_ledger as n11_owner

_ROOT = Path(__file__).resolve().parents[4]
_SOURCE = "architecture/policy_design_case/layer3_gy_confidence_ledger_contract.json"
_HISTORIC_OWNER_FIXTURE = (
    Path(__file__).parent / "fixtures/confidence-ledger-n11-2fa8a69c35.json.gz"
)
_HISTORIC_OWNER_FIXTURE_SHA256 = "dd8f4be3afc8deefade824cb4bb4de0cce0d051fa262abb0c427c157ea770391"


def _historic_source_bytes() -> bytes:
    source = gzip.decompress(_HISTORIC_OWNER_FIXTURE.read_bytes())
    assert hashlib.sha256(source).hexdigest() == _HISTORIC_OWNER_FIXTURE_SHA256
    return source


def historic_n11_owner_artifact() -> dict[str, Any]:
    """Load the independently produced N11 artifact from the 2fa8 test baseline."""

    payload = json.loads(_historic_source_bytes())
    assert n11_owner.validate_payload(payload) == {"status": "pass", "issues": []}
    return payload


def _copy_source(root: Path, *, historical: bool = False) -> Path:
    destination = root / _SOURCE
    destination.parent.mkdir(parents=True, exist_ok=True)
    if historical:
        destination.write_bytes(_historic_source_bytes())
    else:
        shutil.copyfile(_ROOT / _SOURCE, destination)
    return destination


def _ledger_hash(value: object) -> str:
    return n11_owner._ledger_content_hash(value)  # noqa: SLF001


def _rebind_check(check: dict[str, Any], spend: Fraction) -> None:
    check["spend"] = {
        "numerator": spend.numerator,
        "denominator": spend.denominator,
    }
    check["spend_decimal"] = "0" if spend == 0 else "0.02"
    claim_values = {
        "scope_id": check["scope_id"],
        "request_fingerprint": check["request_fingerprint"],
        "claim_ref": check["claim_ref"],
        "null_ref": check["null_ref"],
        "claim_scope_ref": check["claim_scope_ref"],
        "data_window_ref": check["data_window_ref"],
        "filtration_projection_hash": check["filtration_projection_hash"],
        "certificate_role": check["certificate_role"],
        "claim_polarity": check["claim_polarity"],
        "execution_id": check["execution_id"],
        "execution_ordinal": check["execution_ordinal"],
        "schedule_query_index": check["schedule_query_index"],
        "reserved_alpha": check["spend"],
        "registry_content_hash": check["registry_content_hash"],
        "instrument_definition_hash": check["instrument_definition_hash"],
        "proof_profile_hash": check["proof_profile_hash"],
    }
    check["claim_execution_projection_hash"] = _ledger_hash(claim_values)
    check["check_projection_hash"] = _ledger_hash(
        {key: value for key, value in check.items() if key != "check_projection_hash"}
    )


def coherent_over_spend_artifact(
    target_ordinal: int,
    *,
    stale_total: bool = False,
    source_artifact: dict[str, Any] | None = None,
) -> dict[str, Any]:
    artifact = (
        copy.deepcopy(source_artifact)
        if source_artifact is not None
        else json.loads((_ROOT / _SOURCE).read_text(encoding="utf-8"))
    )
    real = artifact["real_ledger_projection"]
    exact_spend = Fraction(1, 50)
    head = real["root_projection_hash"]
    filtrations: dict[str, str] = {}
    current: dict[str, dict[str, Any]] = {}
    for event in real["events"]:
        event["parent_event_projection_hash"] = head
        check = event["check"]
        request_key = check["request_key"]
        if event["event_type"] == "prepared":
            filtrations[request_key] = head
        check["filtration_projection_hash"] = filtrations[request_key]
        check_spend = exact_spend if check["execution_ordinal"] == target_ordinal else Fraction()
        _rebind_check(check, check_spend)
        event["event_projection_hash"] = _ledger_hash(
            {key: value for key, value in event.items() if key != "event_projection_hash"}
        )
        head = event["event_projection_hash"]
        current[request_key] = copy.deepcopy(check)
    real["head_event_projection_hash"] = head
    real["checks"] = [current[key] for key in sorted(current)]
    exact_amount = {
        "numerator": exact_spend.numerator,
        "denominator": exact_spend.denominator,
    }
    real["total_spend"] = {"numerator": 0, "denominator": 1} if stale_total else exact_amount
    real["total_spend_decimal"] = "0.02"
    real["within_budget"] = stale_total
    real["projection_hash"] = _ledger_hash(
        {key: value for key, value in real.items() if key != "projection_hash"}
    )

    checks_by_certificate = {check["certificate_ref"]: check for check in real["checks"]}
    accounted = artifact["accounted_run"]
    for row in accounted["evidence_rows"]:
        check = checks_by_certificate[row["certificate_ref"]]
        row["check_projection_hash"] = check["check_projection_hash"]
        row["claim_execution_projection_hash"] = check["claim_execution_projection_hash"]
        row["spend_numerator"] = check["spend"]["numerator"]
        row["spend_denominator"] = check["spend"]["denominator"]
    accounted["total_spend_numerator"] = exact_spend.numerator
    accounted["total_spend_denominator"] = exact_spend.denominator
    accounted["total_spend_decimal"] = "0.02"
    accounted["projection_hash"] = _ledger_hash(
        {key: value for key, value in accounted.items() if key != "projection_hash"}
    )

    n9 = artifact["n9_promotion_projection"]
    n9["ledger_projection_hash"] = real["projection_hash"]
    n9["total_spend"] = real["total_spend"]
    n9["total_spend_decimal"] = "0.02"
    n9["within_budget"] = real["within_budget"]
    n9["projection_hash"] = _ledger_hash(
        {key: value for key, value in n9.items() if key != "projection_hash"}
    )
    n12 = artifact["n12_epoch_reference_projection"]
    n12["ledger_projection_hash"] = real["projection_hash"]
    n12["projection_hash"] = _ledger_hash(
        {key: value for key, value in n12.items() if key != "projection_hash"}
    )

    consumer_hashes = {
        real["projection_scope"]: real["projection_hash"],
        "n11_accounted_run": accounted["projection_hash"],
        "n9_promotion_certificate": n9["projection_hash"],
        "n12_epoch_reference": n12["projection_hash"],
    }
    for edge in artifact["projection_edges"]:
        if edge["producer_scope"] == real["projection_scope"]:
            edge["producer_projection_hash"] = real["projection_hash"]
        edge["consumer_projection_hash"] = consumer_hashes[edge["consumer_scope"]]
    n11_owner._set_confidence_contract_identities(artifact)  # noqa: SLF001
    return artifact


def owner_issue_codes(artifact: dict[str, Any]) -> set[str]:
    result = n11_owner.validate_payload(artifact)
    return {
        str(issue["code"])
        for issue in result["issues"]
        if isinstance(issue, dict) and "code" in issue
    }


def test_guarded_source_is_catalogued_without_widening_dynamic_projection_ids() -> None:
    service = GovernedProjectionService(_ROOT)
    catalog_ids = {entry.projection_id for entry in service.catalog()}

    assert set(ProjectionId).issubset(catalog_ids)
    assert catalog_ids - set(ProjectionId) == {GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND}
    with pytest.raises(ValueError):
        service.get(GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND.value)


@pytest.mark.parametrize(
    ("projection", "expected_issue"),
    [
        ("real_ledger_projection", "semantic_projection_scope_authority_drift"),
        ("n9_promotion_projection", "real_scope_anchor_binding_drift"),
        ("n12_epoch_reference_projection", "real_scope_anchor_binding_drift"),
    ],
)
def test_owner_refuses_scope_drift_in_each_risk_projection(
    tmp_path: Path,
    projection: str,
    expected_issue: str,
) -> None:
    """A different scope in any one projection invalidates the whole claim."""
    artifact = historic_n11_owner_artifact()
    scope = artifact[projection]["risk_scope"]
    other = artifact["conformance_ledger_projection"]["risk_scope"]["owner_projection_hash"]
    assert other != scope["owner_projection_hash"]
    scope["owner_projection_hash"] = other
    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps(artifact, sort_keys=True), encoding="utf-8")
    resolution = GovernedProjectionService(tmp_path).resolve_guarded_source(
        GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND
    )

    assert resolution.validation is not None
    assert resolution.validation.status == "failed"
    assert expected_issue in resolution.validation.issue_codes
    assert resolution.source is not None
    packet = ConfidenceLedgerRiskSpendProjectionService(tmp_path)._project_resolution(resolution)
    assert isinstance(packet, InvalidConfidenceLedgerRiskSpendPacket)
    assert packet.availability == "invalid_source"
    assert packet.absence_reason == "confidence-ledger source failed owner admission"
    assert packet.source_artifact_content_hash == resolution.source.artifact_content_hash
    assert (
        packet.worker_validation_receipt_hash
        == resolution.validation.worker_validation_receipt_hash
    )


@pytest.mark.parametrize("historical", [False, True], ids=["current", "historical"])
def test_real_owner_artifact_reaches_available_domain_projection(
    tmp_path: Path,
    historical: bool,
) -> None:
    source = _copy_source(tmp_path, historical=historical)
    expected_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    packet = ConfidenceLedgerRiskSpendProjectionService(tmp_path).get()

    assert isinstance(packet, AvailableConfidenceLedgerRiskSpendPacket)
    assert packet.availability == "available"
    assert packet.source.artifact_content_hash == f"sha256:{expected_hash}"
    assert packet.source.validation.status == "passed"
    assert packet.source.validation.issue_codes == ()
    assert packet.source.validation.source_payload_equal is True
    assert packet.worker_validation_receipt_hash.startswith("sha256:")
    assert packet.payload.registry_content_hash == packet.registry_content_hash
    assert packet.payload.source_projection_hash == packet.frozen_semantic_projection_hash
    assert packet.payload.coverage_assessment == "open_world_unresolved"
    assert packet.payload.appointment_posture == "institutional_authority_unappointed"
    assert packet.payload.status == "not_promoted"
    assert len(packet.payload.instrument_definitions) == 13
    assert len(packet.payload.instrument_instances) == 3
    assert len(packet.payload.acquisition_instance_refs) == 2
    assert len(packet.payload.refusal_instance_refs) == 1


def _write_openapi_example_resource(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    raw: bytes,
    *,
    expected_sha256: str | None = None,
) -> Path:
    from polisyos.runtime.http import openapi_contract

    package_root = root / "runtime-http"
    resource = package_root / "_resources" / "confidence_ledger_risk_spend_openapi_example.json"
    resource.parent.mkdir(parents=True)
    resource.write_bytes(raw)
    monkeypatch.setattr(openapi_contract, "files", lambda _package: package_root, raising=False)
    if expected_sha256 is not None:
        monkeypatch.setattr(
            openapi_contract,
            "_CONFIDENCE_LEDGER_RISK_SPEND_OPENAPI_EXAMPLE_SHA256",
            expected_sha256,
        )
    openapi_contract._confidence_ledger_risk_spend_example.cache_clear()
    return resource


def test_openapi_historical_example_resolves_from_package_resources() -> None:
    import hashlib
    from importlib import resources
    from importlib.util import module_from_spec, spec_from_file_location

    package_root = Path(__file__).resolve().parents[4] / "src" / "polisyos" / "runtime" / "http"
    spec = spec_from_file_location(
        "_candidate_runtime_http_resources",
        package_root / "__init__.py",
        submodule_search_locations=[str(package_root)],
    )
    assert spec is not None
    assert spec.loader is not None
    package = module_from_spec(spec)
    spec.loader.exec_module(package)
    raw = (
        resources.files(package)
        .joinpath("_resources")
        .joinpath("confidence_ledger_risk_spend_openapi_example.json")
        .read_bytes()
    )

    assert len(raw) == 151860
    assert hashlib.sha256(raw).hexdigest() == (
        "944918b3935fe325ac0b06ec005f71f6efe185bc5b36af808e3314132853232d"
    )


def test_openapi_documents_pinned_historical_sample_without_live_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import TypeAdapter

    from polisyos.runtime.http import openapi_contract
    from polisyos.runtime.http.app import (
        create_runtime_api_app,
        export_runtime_openapi_schema,
    )
    from polisyos.runtime.http.services.confidence_ledger_risk_spend_contracts import (
        ConfidenceLedgerRiskSpendPacket,
    )

    source_resource = (
        Path(__file__).resolve().parents[4]
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "_resources"
        / "confidence_ledger_risk_spend_openapi_example.json"
    )
    package_root = source_resource.parent.parent
    monkeypatch.setattr(openapi_contract, "files", lambda _package: package_root, raising=False)

    def owner_must_not_run(
        _service: ConfidenceLedgerRiskSpendProjectionService,
        **_kwargs: object,
    ) -> None:
        raise AssertionError("OpenAPI documentation called the live owner")

    monkeypatch.setattr(ConfidenceLedgerRiskSpendProjectionService, "get", owner_must_not_run)
    openapi_contract._confidence_ledger_risk_spend_example.cache_clear()
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        enable_security_middlewares=False,
    )

    schema = export_runtime_openapi_schema(app=app)
    operation = schema["paths"][
        "/api/v1/exports/governed-projections/confidence-ledger-risk-spend"
    ]["get"]
    content = operation["responses"]["200"]["content"]["application/json"]
    example_object = content["examples"]["default"]
    example = example_object["value"]
    parsed = TypeAdapter(ConfidenceLedgerRiskSpendPacket).validate_json(
        json.dumps(example, ensure_ascii=False),
        strict=True,
    )

    assert operation["operationId"] == "get_confidence_ledger_risk_spend_projection"
    assert content["schema"]["discriminator"]["propertyName"] == "availability"
    assert set(content["schema"]["discriminator"]["mapping"]) == {
        "available",
        "source_blocked",
        "artifact_missing",
        "invalid_source",
    }
    assert isinstance(parsed, AvailableConfidenceLedgerRiskSpendPacket)
    assert example_object["summary"] == "Historical owner-validated documentation sample"
    description = example_object["description"]
    assert "not a current availability or freshness claim" in description
    assert "be0bdb2bd2ac8d6a7dbb5eda6dbd25aac7516bf4" in description
    assert "2026-02-11T12:00:00Z" in description
    assert parsed.source.artifact_content_hash == (
        "sha256:dd8f4be3afc8deefade824cb4bb4de0cce0d051fa262abb0c427c157ea770391"
    )
    assert parsed.source.validation.bound_dependency_aggregate_identity == (
        "sha256:4a0fd9f4e6ce949f538bbd8219afa144498fbc4bd8c1c0c2ab9ba12eea6c17aa"
    )
    assert parsed.worker_validation_receipt_hash == (
        "sha256:74d4f2214adfcc1405f4ed46ef0d320c84be3f7217e8d9b756e8dee22af1e7ee"
    )
    assert parsed.availability == "available"
    assert parsed.payload.coverage_assessment == "open_world_unresolved"
    assert parsed.payload.status == "not_promoted"


def test_openapi_rejects_changed_historical_example_bytes_before_schema_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from polisyos.runtime.http.app import create_runtime_api_app

    _write_openapi_example_resource(monkeypatch, tmp_path, b"{}\n")
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        enable_security_middlewares=False,
    )

    with pytest.raises(ValueError, match="pinned SHA-256"):
        app.openapi()


def test_openapi_rejects_rebound_historical_time_even_with_matching_file_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    from polisyos.runtime.http.app import create_runtime_api_app

    sample = (
        Path(__file__).resolve().parents[4]
        / "src"
        / "polisyos"
        / "runtime"
        / "http"
        / "_resources"
        / "confidence_ledger_risk_spend_openapi_example.json"
    )
    example = json.loads(sample.read_text(encoding="utf-8"))
    example["freshness"]["observed_at"] = "2026-02-11T12:01:00Z"
    raw = json.dumps(example, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    _write_openapi_example_resource(
        monkeypatch,
        tmp_path,
        raw,
        expected_sha256=hashlib.sha256(raw).hexdigest(),
    )
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        enable_security_middlewares=False,
    )

    with pytest.raises(ValueError, match="historical provenance"):
        app.openapi()


def test_openapi_rejects_malformed_pinned_example_before_schema_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    from pydantic import ValidationError

    from polisyos.runtime.http.app import create_runtime_api_app

    raw = b'{"availability":"available"}'
    _write_openapi_example_resource(
        monkeypatch,
        tmp_path,
        raw,
        expected_sha256=hashlib.sha256(raw).hexdigest(),
    )
    app = create_runtime_api_app(
        cas_root=tmp_path / "cas",
        enable_security_middlewares=False,
    )

    with pytest.raises(ValidationError):
        app.openapi()


def _assert_coherent_owner_over_spend_reaches_detail_free_source_blocker(
    tmp_path: Path,
    *,
    source_artifact: dict[str, Any] | None = None,
) -> None:
    artifacts = tuple(
        coherent_over_spend_artifact(index, source_artifact=source_artifact) for index in range(3)
    )
    expected_codes = {
        "semantic_forged_spend_row",
        "semantic_deterministic_spend_nonzero",
        "deterministic_real_run_spend_nonzero",
    }
    assert all(owner_issue_codes(artifact) == expected_codes for artifact in artifacts)
    stale_total_artifact = coherent_over_spend_artifact(
        2,
        stale_total=True,
        source_artifact=source_artifact,
    )
    assert owner_issue_codes(stale_total_artifact) == {
        *expected_codes,
        "semantic_total_spend_drift",
        "semantic_budget_status_drift",
    }

    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps(stale_total_artifact, sort_keys=True), encoding="utf-8")
    packet = ConfidenceLedgerRiskSpendProjectionService(tmp_path).get()

    assert isinstance(packet, SourceBlockedConfidenceLedgerRiskSpendPacket)
    assert packet.source_blocked_reason is SourceBlockedReason.OVER_SPEND
    assert packet.freshness.state == "observed"
    assert packet.freshness.source_as_of == packet.as_of == packet.replay_pins.source_as_of
    assert packet.worker_validation_receipt_hash.startswith("sha256:")
    assert packet.projection_hash.startswith("sha256:")
    assert packet.replay_address.startswith(packet.stable_address + "?")


def test_coherent_owner_over_spend_reaches_detail_free_source_blocker(
    tmp_path: Path,
) -> None:
    """Apply the spend control to the current guarded-source document."""
    _assert_coherent_owner_over_spend_reaches_detail_free_source_blocker(tmp_path)


def test_historical_owner_over_spend_reaches_detail_free_source_blocker(
    tmp_path: Path,
) -> None:
    """Apply the same spend control to the pinned accepted owner document."""
    _assert_coherent_owner_over_spend_reaches_detail_free_source_blocker(
        tmp_path,
        source_artifact=historic_n11_owner_artifact(),
    )


@pytest.mark.parametrize("over_spend", [False, True])
def test_owner_freshness_must_match_before_specializing_the_verdict(
    tmp_path: Path, over_spend: bool
) -> None:
    """Only an observed source or an independently classified blocker has replay pins."""
    baseline = historic_n11_owner_artifact()
    document = coherent_over_spend_artifact(0, source_artifact=baseline) if over_spend else baseline
    path = tmp_path / _SOURCE
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
    result = GovernedProjectionService(tmp_path).resolve_guarded_source(
        GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND
    )
    service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)
    packet = service._project_resolution(result)
    if over_spend:
        assert isinstance(packet, SourceBlockedConfidenceLedgerRiskSpendPacket)
        assert result.freshness.state == "invalid_source"
        assert result.validation is not None and result.validation.status == "failed"
    else:
        assert isinstance(packet, AvailableConfidenceLedgerRiskSpendPacket)
        assert result.freshness.state == "observed"
    assert packet.freshness.state == "observed"
    assert packet.freshness.observed_at == result.freshness.observed_at
    assert packet.freshness.source_as_of == result.freshness.source_as_of
    assert packet.freshness.basis == result.freshness.basis

    wrong_state = "observed" if over_spend else "invalid_source"
    for change in ({"state": wrong_state}, {"source_as_of": None}):
        changed = replace(result, freshness=result.freshness.model_copy(update=change))
        denied = service._project_resolution(changed)
        assert isinstance(denied, InvalidConfidenceLedgerRiskSpendPacket)
        assert denied.freshness.state == "invalid_source"
        assert denied.replay_pins is None and denied.source_blocked_reason is None


def _assert_over_spend_cannot_hide_a_rebound_epoch_scope(
    tmp_path: Path,
    *,
    source_artifact: dict[str, Any] | None = None,
) -> None:
    """A rehashed epoch from the conformance scope must still invalidate the source."""
    artifact = coherent_over_spend_artifact(
        2,
        stale_total=True,
        source_artifact=source_artifact,
    )
    original = owner_issue_codes(artifact)
    assert "n12_projection_owner_binding_drift" not in original
    assert "semantic_budget_status_drift" in original

    epoch = artifact["n12_epoch_reference_projection"]
    epoch["scope_anchor_ref"] = artifact["conformance_ledger_projection"]["scope_anchor_ref"]
    epoch["projection_hash"] = _ledger_hash(
        {key: value for key, value in epoch.items() if key != "projection_hash"}
    )
    for edge in artifact["projection_edges"]:
        if edge["consumer_scope"] == "n12_epoch_reference":
            edge["consumer_projection_hash"] = epoch["projection_hash"]
    n11_owner._set_confidence_contract_identities(artifact)  # noqa: SLF001

    observed = owner_issue_codes(artifact)
    assert observed == original | {
        "real_scope_anchor_binding_drift",
        "n12_projection_owner_binding_drift",
    }
    with pytest.raises(ValueError, match="allowset"):
        validate_over_spend_allowset(
            derived_codes=(*derive_over_spend_allowset(), "n12_projection_owner_binding_drift")
        )

    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps(artifact, sort_keys=True), encoding="utf-8")
    packet = ConfidenceLedgerRiskSpendProjectionService(tmp_path).get()
    assert isinstance(packet, InvalidConfidenceLedgerRiskSpendPacket)
    assert packet.worker_validation_receipt_hash is not None


def test_over_spend_cannot_hide_a_rebound_epoch_scope(tmp_path: Path) -> None:
    """Keep the negative control bound to the current guarded-source document."""
    _assert_over_spend_cannot_hide_a_rebound_epoch_scope(tmp_path)


def test_historical_over_spend_cannot_hide_a_rebound_epoch_scope(
    tmp_path: Path,
) -> None:
    """Keep the same negative control for the pinned accepted owner document."""
    _assert_over_spend_cannot_hide_a_rebound_epoch_scope(
        tmp_path,
        source_artifact=historic_n11_owner_artifact(),
    )


def test_missing_malformed_and_forged_sources_fail_closed_distinctly(
    tmp_path: Path,
) -> None:
    service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)
    missing = service.get()
    assert isinstance(missing, ArtifactMissingConfidenceLedgerRiskSpendPacket)

    source = tmp_path / _SOURCE
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("{", encoding="utf-8")
    malformed = ConfidenceLedgerRiskSpendProjectionService(tmp_path).get()
    assert isinstance(malformed, InvalidConfidenceLedgerRiskSpendPacket)
    assert malformed.source_artifact_content_hash is not None

    forged_artifact = json.loads((_ROOT / _SOURCE).read_text(encoding="utf-8"))
    forged_artifact["registry_projection"]["projection_hash"] = "sha256:" + "0" * 64
    source.write_text(json.dumps(forged_artifact, sort_keys=True), encoding="utf-8")
    forged = ConfidenceLedgerRiskSpendProjectionService(tmp_path).get()
    assert isinstance(forged, InvalidConfidenceLedgerRiskSpendPacket)
    assert forged.source_artifact_content_hash is not None
    assert forged.worker_validation_receipt_hash is not None


def test_requested_projection_must_equal_owner_artifact_projection(tmp_path: Path) -> None:
    source = _copy_source(tmp_path)
    artifact = json.loads(source.read_text(encoding="utf-8"))
    requested = artifact["conformance_ledger_projection"]

    result = GovernedProjectionService(tmp_path).resolve_guarded_source(
        GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND,
        projection_payload=requested,
    )

    assert result.validation.status == "failed"
    assert "source_projection_payload_mismatch" in result.validation.issue_codes
    assert result.source_payload_equal is False


class _FixedGuardedSourceService:
    """Attempt the forbidden hand-authored owner-resolution seam."""

    def __init__(self, resolution: GuardedProjectionSourceResolution) -> None:
        self._resolution = resolution

    def resolve_guarded_source(
        self,
        projection_id: GuardedProjectionId,
    ) -> GuardedProjectionSourceResolution:
        assert projection_id is GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND
        return self._resolution


def _coherent_hand_authored_over_spend_resolution(
    resolution: GuardedProjectionSourceResolution,
) -> GuardedProjectionSourceResolution:
    assert resolution.source is not None
    assert resolution.validation is not None
    source_payload = resolution.source.model_dump(mode="python")
    validation_payload = resolution.validation.model_dump(mode="python")
    validation_payload.update(
        {
            "status": "failed",
            "semantic_projection_hash": None,
            "issue_codes": ("semantic_total_spend_drift",),
            "recomputed_total_spend_numerator": 2,
            "recomputed_total_spend_denominator": 100,
            "registry_delta_numerator": 1,
            "registry_delta_denominator": 100,
        }
    )
    validation = ProjectionSourceValidation.model_validate(validation_payload)
    source_payload["validation"] = validation.model_dump(mode="python")
    source = ProjectionSourceIdentity.model_validate(source_payload)
    return replace(
        resolution,
        availability=ProjectionAvailability.INVALID_SOURCE,
        source=source,
        validation=validation,
    )


@pytest.mark.parametrize("historical", [False, True], ids=["registered", "historic"])
def test_hand_authored_typed_resolution_cannot_enter_supported_service_api(
    tmp_path: Path,
    historical: bool,
) -> None:
    root = tmp_path if historical else _ROOT
    if historical:
        _copy_source(root, historical=True)
    resolution = GovernedProjectionService(root).resolve_guarded_source(
        GuardedProjectionId.CONFIDENCE_LEDGER_RISK_SPEND
    )
    assert resolution.validation is not None
    assert resolution.validation.status == "passed"
    forged = _coherent_hand_authored_over_spend_resolution(resolution)
    assert forged.availability is ProjectionAvailability.INVALID_SOURCE
    assert forged.validation is not None
    assert forged.validation.issue_codes == ("semantic_total_spend_drift",)

    with pytest.raises(TypeError, match="source_service"):
        ConfidenceLedgerRiskSpendProjectionService(
            root,
            source_service=_FixedGuardedSourceService(forged),  # type: ignore[call-arg]
        )


@pytest.mark.parametrize("historical", [False, True], ids=["registered", "historic"])
def test_guarded_owner_validation_executes_per_request_and_cannot_be_seeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    historical: bool,
) -> None:
    """Never reuse or accept a candidate in place of a guarded owner execution."""

    _copy_source(tmp_path, historical=historical)
    monkeypatch.setattr(governed_sources, "_OWNER_VALIDATION_CACHE", {})
    real_run = governed_sources.subprocess.run
    owner_worker_runs = 0

    def count_real_owner_runs(
        *args: Any,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal owner_worker_runs
        owner_worker_runs += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(
        governed_sources.subprocess,
        "run",
        count_real_owner_runs,
    )
    service = ConfidenceLedgerRiskSpendProjectionService(tmp_path)

    first = service.get()
    unchanged = service.get()

    assert isinstance(first, AvailableConfidenceLedgerRiskSpendPacket)
    assert isinstance(unchanged, AvailableConfidenceLedgerRiskSpendPacket)
    assert unchanged.worker_validation_receipt_hash == first.worker_validation_receipt_hash
    assert owner_worker_runs == 2
    assert governed_sources._OWNER_VALIDATION_CACHE == {}  # noqa: SLF001
    with pytest.raises(TypeError, match="packet_candidate"):
        service.get(
            packet_candidate=unchanged,  # type: ignore[call-arg]
        )
    assert governed_sources._OWNER_VALIDATION_CACHE == {}  # noqa: SLF001
    assert owner_worker_runs == 2


@pytest.mark.parametrize("historical", [False, True], ids=["registered", "historic"])
def test_external_pythonpath_hook_change_reexecutes_guarded_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    historical: bool,
) -> None:
    """Observe changed execution code even when it is outside the artifact root."""

    artifact_root = tmp_path / "artifact-root"
    hook_root = tmp_path / "external-hook"
    _copy_source(artifact_root, historical=historical)
    hook_root.mkdir()
    hook = hook_root / "sitecustomize.py"
    hook.write_text("# initial no-op owner hook\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(hook_root))
    monkeypatch.setattr(governed_sources, "_OWNER_VALIDATION_CACHE", {})
    real_run = governed_sources.subprocess.run
    owner_worker_runs = 0

    def count_real_owner_runs(
        *args: Any,
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal owner_worker_runs
        owner_worker_runs += 1
        return real_run(*args, **kwargs)

    monkeypatch.setattr(
        governed_sources.subprocess,
        "run",
        count_real_owner_runs,
    )
    service = ConfidenceLedgerRiskSpendProjectionService(artifact_root)

    first = service.get()
    assert isinstance(first, AvailableConfidenceLedgerRiskSpendPacket)
    assert owner_worker_runs == 1

    hook.write_text(
        """from tools.quality.validation import check_layer3_gy_confidence_ledger as owner

original_validate_payload = owner.validate_payload


def reject_payload(payload):
    result = original_validate_payload(payload)
    result[\"issues\"] = [*result[\"issues\"], {\"code\": \"outside_diagnostic\"}]
    return result


owner.validate_payload = reject_payload
""",
        encoding="utf-8",
    )
    changed_hook = service.get()

    assert isinstance(changed_hook, InvalidConfidenceLedgerRiskSpendPacket)
    assert owner_worker_runs == 2
    assert governed_sources._OWNER_VALIDATION_CACHE == {}  # noqa: SLF001
