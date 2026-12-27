"""Keep historical package revisions out of new mandate issuance."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from polisyos.core.artifacts import Ed25519Signer, KeyPair, PutOptions, SchemaInfo
from polisyos.runtime.quality import policy_package as package_owner
from polisyos.runtime.quality.policy_package import (
    PackageMandateProfile,
    PackageMandateSigner,
    PolicyPackageMandate,
    PolicyPackageMandateRequest,
    PolicyPackageTrust,
    execute_policy_package,
    persist_mandated_policy_package,
    persist_policy_package_mandate,
    persist_policy_package_mandate_profile,
    read_policy_package,
)
from tests._helpers.policy_package import build_policy_package_case


@pytest.mark.integration
def test_new_mandate_refuses_historical_v1_package_source(tmp_path) -> None:
    """A signed grant cannot turn a physical-only package receipt into a current basis."""
    case = build_policy_package_case(tmp_path)
    request = case.requests["capacity_clash"]
    current_ref = execute_policy_package(case.store, request, trust=case.trust)
    current = package_owner._read_package_receipt(case.store, current_ref)

    legacy = current.model_copy(update={"rule_version": package_owner._LEGACY_RULE})
    legacy_ref = case.store.put_json(
        legacy.model_dump(mode="json"),
        PutOptions(
            kind=legacy.ARTIFACT_KIND,
            media_type=legacy.ARTIFACT_MEDIA_TYPE,
            schema=SchemaInfo(name=legacy.ARTIFACT_SCHEMA_NAME, version="1.0"),
            producer=package_owner._PRODUCER,
            inputs=package_owner._inputs(legacy),
        ),
        return_selected_profile=True,
    )
    package = read_policy_package(case.store, legacy_ref, trust=case.trust)
    assert package.rule_version == "local_selected_package.v1"
    assert package.capacity_evaluation == "physical_slots_only.v1"
    assert package.capacity_limitation == "package_historical_capacity_requires_reissue"

    now = datetime.now(UTC).replace(microsecond=0)
    today = now.date()
    valid_until = today + timedelta(days=30)
    registrar_key = KeyPair.generate()
    party_key = KeyPair.generate()
    second_party_key = KeyPair.generate()
    measure_ids = tuple(sorted(request.legal_refs))
    assert len(measure_ids) >= 2
    profile = PackageMandateProfile(
        profile_id="historical-package-mandate-gate",
        appointments=(
            PackageMandateSigner(
                party_id="historical-mandate-party-a",
                signer_identity="historical-mandate-issuer-a",
                public_key_pem=party_key.public_pem().decode("ascii"),
                scope=request.legal_scope,
                measures=(measure_ids[0],),
                valid_from=today,
                valid_until=valid_until,
                max_service_slots=100,
            ),
            PackageMandateSigner(
                party_id="historical-mandate-party-b",
                signer_identity="historical-mandate-issuer-b",
                public_key_pem=second_party_key.public_pem().decode("ascii"),
                scope=request.legal_scope,
                measures=(measure_ids[1],),
                valid_from=today,
                valid_until=valid_until,
                max_service_slots=100,
            ),
        ),
    )
    profile_ref = persist_policy_package_mandate_profile(case.store, profile)
    case.store.sign_artifact(
        profile_ref,
        Ed25519Signer(registrar_key.private_key),
        signer_identity="historical-package-registrar",
    )
    trust = PolicyPackageTrust.model_validate(
        {
            **case.trust.model_dump(mode="python"),
            "mandate_profile_ref": profile_ref,
            "mandate_profile_identity": "historical-package-registrar",
            "mandate_profile_public_key_pem": registrar_key.public_pem().decode("ascii"),
        }
    )

    grant = PolicyPackageMandate(
        record_type="grant",
        mandate_id="new-grant-on-historical-package",
        party_id="historical-mandate-party-a",
        package_ref=legacy_ref,
        policy_ref=package.policy_ref,
        scope=request.legal_scope,
        measures=(measure_ids[0],),
        valid_from=today,
        valid_until=valid_until,
        max_service_slots=40,
        basis_refs=(request.legal_refs[measure_ids[0]],),
        issued_at=now,
        effective_from=today,
    )
    grant_ref = persist_policy_package_mandate(case.store, grant)
    case.store.sign_artifact(
        grant_ref,
        Ed25519Signer(party_key.private_key),
        signer_identity="historical-mandate-issuer-a",
    )

    with pytest.raises(ValueError, match="package_historical_capacity_requires_reissue"):
        persist_mandated_policy_package(
            case.store,
            PolicyPackageMandateRequest(
                source_package_ref=legacy_ref,
                mandate_refs=(grant_ref,),
                evaluated_at=now,
            ),
            trust=trust,
        )
