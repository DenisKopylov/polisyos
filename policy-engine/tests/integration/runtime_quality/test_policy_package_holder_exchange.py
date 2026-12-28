"""Exercise the Fabric holder worker and scoped recipient through package composition."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from polisyos.core.artifacts import ArtifactRef, Ed25519Signer, FileSystemCAS, KeyPair
from polisyos.fabric import HolderComputeQuery, HolderComputeReceiver
from polisyos.fabric.connectors.federation.holder_execution import (
    HolderComputeMeasure,
    HolderMetricDefinition,
)
from polisyos.fabric.ingestion.source_rights import (
    SignedSourceUseGrant,
    SignedSourceUseRevocation,
    SourceDateWindow,
    SourceHolder,
    SourceRightsJournal,
    SourceUseRequest,
    SourceUseRevocation,
)
from polisyos.runtime.quality.policy_package import (
    PackageMandateProfile,
    PackageMandateSigner,
    PolicyPackageMandate,
    PolicyPackageMandatedRead,
    PolicyPackageMandateRequest,
    PolicyPackagePartyView,
    PolicyPackageReaderRequest,
    PolicyPackageTrust,
    execute_policy_package,
    persist_policy_package_mandate,
    persist_policy_package_mandate_profile,
    persist_policy_package_reader_request,
    read_policy_package,
)
from polisyos.runtime.quality.policy_package_exchange import (
    PackageHolderCapacityProfile,
    PackageHolderExchangeTrust,
    package_holder_capacity_purpose,
)
from tests._helpers.policy_package import build_policy_package_case
from tests.integration.fabric.connectors.federation.test_holder_execution import (
    _COMPARE,
    _HOLDER,
    _RECEIVE,
    _RECIPIENT,
    _bounded_worker_run,
    _runtime_receiver,
    _signed_grant,
)

if TYPE_CHECKING:
    from typing import Any

    from pydantic import BaseModel

pytest_plugins = ("tests._helpers.runtime_http",)

_ORACLE = """
import csv, json, sys

def monthly(path, month):
    with open(path, encoding="utf-8") as fixture:
        return sum(int(r["measure"]) for r in csv.DictReader(fixture)
                   if r["period"].startswith(month))

a = monthly(sys.argv[1], "2024-01")
b = monthly(sys.argv[2], "2024-01")
reduced = monthly(sys.argv[2], "2024-02")
print(json.dumps({"limits": [a, b, reduced],
                  "joint": ["a", "b"] if a >= 40 and b >= 40 else [],
                  "joint_slots": 80 if a >= 40 and b >= 40 else None,
                  "residue": ["a", "c"] if a >= 80 else ["a"],
                  "reduced_joint": ["a", "b"] if a >= 40 and reduced >= 40 else []}))
"""


def _write_json(parent: Path, filename: str, value: BaseModel) -> Path:
    target = parent / filename
    target.write_text(value.model_dump_json(indent=2), encoding="utf-8")
    return target


def _private_fixture(values: tuple[tuple[int, int, int], ...]) -> bytes:
    lines = ["period,measure,protected_unit,restricted"]
    for month, series in enumerate(values, 1):
        for day, measure in enumerate(series, 1):
            lines.append(f"2024-{month:02}-0{day},{measure},u{month}{day},holder-private-canary")
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.integration
def test_holder_exchange_changes_native_mandate_composition_and_scoped_reads(
    tmp_path: Path, runtime_api_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lower aggregate, swapped receipt, expiration or revocation cannot qualify B's action."""
    retained_root = os.environ.get("POLISYOS_L0806_EVIDENCE_ROOT")
    if retained_root is None:
        fixture = build_policy_package_case(tmp_path / "project")
        store, base_trust = fixture.store, fixture.trust
        base_ref = execute_policy_package(
            store, fixture.requests["capacity_dependency"], trust=base_trust
        )
    else:
        retained = Path(retained_root)
        cas = shutil.copytree(retained / "cas", tmp_path / "project" / "cas")
        store = FileSystemCAS(cas)
        base_trust = PolicyPackageTrust.model_validate_json((retained / "trust.json").read_bytes())
        base_ref = ArtifactRef.model_validate_json(
            (retained / "capacity_dependency-ref.json").read_bytes()
        )
    package = read_policy_package(store, base_ref, trust=base_trust)
    source_request = package.request
    purpose = package_holder_capacity_purpose(base_ref)

    holders = {
        "a": _HOLDER,
        "b": SourceHolder(
            issuer_id="independent-package-holder-b",
            tenant_id="00000000-0000-0000-0000-000000000033",
            cell_id="holder-package-b",
        ),
    }
    data = {
        "a": _private_fixture(((29, 31, 20),)),
        "b": _private_fixture(((13, 14, 13), (13, 13, 13))),
    }
    authorities = {party: Ed25519PrivateKey.generate() for party in holders}
    workers = {party: Ed25519PrivateKey.generate() for party in holders}
    roots = {party: tmp_path / f"holder-{party}" for party in holders}
    keys = {
        holder: authorities[party].public_key().public_bytes_raw()
        for party, holder in holders.items()
    }
    rights_path = tmp_path / "recipient-rights.sqlite3"
    rights = SourceRightsJournal(rights_path, holder_keys=keys)
    definition = HolderMetricDefinition(
        metric_revision="authorized-service-slots-v1",
        denominator_definition="distinct-service-capacity-units",
        time_origin="allocation-period-start",
    )
    exchange: dict[str, tuple[PackageHolderCapacityProfile, ArtifactRef]] = {}
    worker_pids = {}
    receipt_bytes = {}
    grant_digests = {}
    received_totals = {}
    for party, holder in holders.items():
        root = roots[party]
        approved = root / "approved"
        approved.mkdir(parents=True)
        (approved / "approved.csv").write_bytes(data[party])
        secret = root / "private-signing-key"
        secret.touch(mode=0o600, exist_ok=False)
        secret.write_bytes(workers[party].private_bytes_raw())
        measure = HolderComputeMeasure(
            source_id="closed-source",
            source_sha256=f"sha256:{sha256(data[party]).hexdigest()}",
            unit="service-slots",
            definition=definition,
        )
        profile_id = measure.jurisdiction_profile_id()
        (root / "site-profile.json").write_text(
            json.dumps(
                {
                    "holder": holder.model_dump(mode="json"),
                    "measure": measure.model_dump(mode="json"),
                    "execution_profile": profile_id,
                }
            )
        )
        holder_rights = SourceRightsJournal(
            root / "rights.sqlite3", holder_keys={holder: keys[holder]}
        )
        queries = {
            f"package-capacity-{party}-{month}": HolderComputeQuery(
                use=SourceUseRequest(
                    grant_id=f"package-capacity-{party}-{month}",
                    source_id=measure.source_id,
                    source_sha256=measure.source_sha256,
                    purpose=purpose,
                    audience="package-composer",
                    window=SourceDateWindow(start=date(2024, month, 1), end=date(2024, month, 3)),
                ),
                execution_profile=profile_id,
                idempotency_key=f"measure-{party}-{month}",
            )
            for month in range(1, 2 if party == "a" else 3)
        }
        for name, query in queries.items():
            fixture_grant = _signed_grant(authorities[party], query.use, holder=holder).grant
            bounded_grant = fixture_grant.model_copy(
                update={"expires_at": fixture_grant.issued_at + timedelta(minutes=30)}
            )
            signed_grant = SignedSourceUseGrant(
                grant=bounded_grant,
                signature=authorities[party].sign(bounded_grant.signature_payload()).hex(),
            )
            assert holder_rights.issue(signed_grant) == rights.issue(signed_grant)
            grant_digests[name] = rights.current_head(query.use.grant_id).grant_event_sha256
        worker = _bounded_worker_run(root, authorities[party], queries)
        worker_pids[party] = worker["pid"]
        public_key = workers[party].public_key().public_bytes_raw()
        receiver = HolderComputeReceiver(
            rights=rights,
            holder=holder,
            execution_profile=profile_id,
            signer_public_key=public_key,
            minimum_units=3,
            comparison_measure=measure,
        )
        client, headers = _runtime_receiver(
            runtime_api_env, monkeypatch, store.root, receiver, next(iter(queries.values())).use
        )
        with client as session:
            for name, query in queries.items():
                signed = worker["results"][name]
                wire = {"query": query.model_dump(mode="json"), "receipt": signed}
                intake = session.post(
                    _RECEIVE, headers=headers(_RECIPIENT.subject, name), json=wire
                )
                assert intake.status_code == 200, intake.text
                ref = ArtifactRef.model_validate(intake.json())
                compared = session.post(
                    _COMPARE,
                    headers=headers(_RECIPIENT.subject, f"read-{name}"),
                    json={
                        "query": wire["query"],
                        "receipt_ref": intake.json(),
                        "unit": "service-slots",
                        "target": 40,
                    },
                )
                assert compared.status_code == 200, compared.text
                assert "holder-private-canary" not in intake.text + compared.text + json.dumps(
                    signed
                )
                exchange[name] = (
                    PackageHolderCapacityProfile(
                        holder=holder,
                        authority_public_key=keys[holder].hex(),
                        receipt_public_key=public_key.hex(),
                        measure=measure,
                        query=query,
                        minimum_units=3,
                    ),
                    ref,
                )
                receipt_bytes[name] = signed
                received_totals[name] = compared.json()["observed_total"]
    assert len(set(worker_pids.values())) == len(holders)
    assert all(
        b"holder-private-canary" not in path.read_bytes()
        for path in store.root.rglob("*")
        if path.is_file()
    )

    oracle_run = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            _ORACLE,
            *(str(root / "approved" / "approved.csv") for root in roots.values()),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    oracle = json.loads(oracle_run.stdout)
    assert list(received_totals.values()) == oracle["limits"] == [80, 40, 39]
    now = datetime.now(UTC).replace(microsecond=0)
    start = now.date()
    end = start + timedelta(days=1)

    party_keys = {party: KeyPair.generate() for party in holders}
    registrar = KeyPair.generate()
    allowed = {"a": ("a", "c"), "b": ("b",)}
    appointment_limits = {"a": 80, "b": 40}
    orders = {"a": (), "b": (("a", "b"),)}
    a_profile, a_receipt = exchange["package-capacity-a-1"]
    b_profile, b_receipt = exchange["package-capacity-b-1"]
    reduced_profile, reduced_receipt = exchange["package-capacity-b-2"]

    def sign(ref: ArtifactRef, key: KeyPair, identity: str) -> ArtifactRef:
        store.sign_artifact(ref, Ed25519Signer(key.private_key), signer_identity=identity)
        return ref

    def trust_file(label: str, b: PackageHolderCapacityProfile) -> Path:
        parties = (
            PackageMandateSigner(
                party_id=party,
                signer_identity=f"party-{party}",
                public_key_pem=party_keys[party].public_pem().decode("ascii"),
                scope=source_request.legal_scope,
                measures=allowed[party],
                valid_from=start,
                valid_until=end + timedelta(days=7),
                max_service_slots=appointment_limits[party],
                required_order=orders[party],
                holder_capacity=profile,
            )
            for party, profile in (("a", a_profile), ("b", b))
        )
        roster = PackageMandateProfile(profile_id=f"training-{label}", appointments=tuple(parties))
        profile_ref = sign(
            persist_policy_package_mandate_profile(store, roster), registrar, "registrar"
        )
        trust = base_trust.model_copy(
            update={
                "mandate_profile_ref": profile_ref,
                "mandate_profile_identity": "registrar",
                "mandate_profile_public_key_pem": registrar.public_pem().decode("ascii"),
                "holder_exchange": PackageHolderExchangeTrust(
                    rights_journal_path=rights_path, recipient=_RECIPIENT
                ),
            }
        )
        return _write_json(tmp_path, f"{label}-trust.json", trust)

    original_trust = trust_file("normal", b_profile)
    reduced_trust = trust_file("reduced", reduced_profile)

    def grant_ref(
        party: str, receipt: ArtifactRef, *, valid_until: date, label: str
    ) -> ArtifactRef:
        mandate = PolicyPackageMandate(
            record_type="grant",
            mandate_id=f"grant-{party}-{label}",
            party_id=party,
            package_ref=base_ref,
            policy_ref=package.policy_ref,
            scope=source_request.legal_scope,
            measures=allowed[party],
            valid_from=start,
            valid_until=valid_until,
            max_service_slots=appointment_limits[party],
            required_order=orders[party],
            basis_refs=tuple(source_request.legal_refs[measure] for measure in allowed[party]),
            holder_capacity_ref=receipt,
            issued_at=now,
            effective_from=start,
        )
        return sign(
            persist_policy_package_mandate(store, mandate), party_keys[party], f"party-{party}"
        )

    a_grant = grant_ref("a", a_receipt, valid_until=end + timedelta(days=2), label="normal")
    b_grant = grant_ref("b", b_receipt, valid_until=end, label="normal")
    reduced = grant_ref("b", reduced_receipt, valid_until=end, label="lower-capacity")
    wrong_party = grant_ref("b", a_receipt, valid_until=end, label="wrong-party")
    wrong_window = grant_ref("b", reduced_receipt, valid_until=end, label="wrong-window")

    def cli(
        trust: Path, selector: str, path: Path, *extra: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "tools.ops_runners.runtime_cli",
                "scientist",
                "review-policy-package",
                "--cas-root",
                str(store.root),
                "--trust",
                str(trust),
                selector,
                str(path),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=150,
        )

    def compose(
        label: str,
        trust: Path,
        grants: tuple[ArtifactRef, ...],
        *,
        predecessor: ArtifactRef = base_ref,
        when: datetime = now,
    ) -> PolicyPackageMandatedRead:
        request = PolicyPackageMandateRequest(
            source_package_ref=predecessor, mandate_refs=grants, evaluated_at=when
        )
        result = cli(trust, "--request", _write_json(tmp_path, f"{label}-request.json", request))
        assert result.returncode == 0, result.stderr
        return PolicyPackageMandatedRead.model_validate_json(result.stdout)

    initial = compose("initial", original_trust, (a_grant, b_grant))
    assert initial.mandate_review.joint_stage == ()
    assert initial.mandate_review.joint_service_slots is None
    assert initial.mandate_review.joint_status == "limited"
    assert "native_arm_scope_or_authority_not_established" in initial.mandate_review.reasons
    joint_arm = next(arm for arm in initial.package.pairs if arm.measures == tuple(oracle["joint"]))
    assert joint_arm.service_slots_used == oracle["joint_slots"]
    assert joint_arm.modeled_status == "admissible" and joint_arm.status == "limited"
    single_party = next(
        arm for arm in initial.package.pairs if arm.measures == tuple(oracle["residue"])
    )
    assert single_party.modeled_status == "admissible" and single_party.status == "limited"
    evidence = os.environ.get("POLISYOS_L1102_FEDERATED_EVIDENCE_DIR")
    out = Path(evidence) if evidence is not None else None
    if out is not None:
        out.mkdir(parents=True, exist_ok=False)
        _write_json(out, "initial-native-read.json", initial)
    with ThreadPoolExecutor(max_workers=2) as separate_reads:
        changed_capacity = separate_reads.submit(
            compose, "lower-capacity", reduced_trust, (a_grant, reduced)
        )
        ineligible = {
            label: separate_reads.submit(compose, label, original_trust, (a_grant, ref))
            for label, ref in (("wrong-party", wrong_party), ("wrong-window", wrong_window))
        }
        expired = separate_reads.submit(
            compose,
            "expired-mandate",
            original_trust,
            (a_grant, b_grant),
            when=now + timedelta(days=1),
        )
        revised = changed_capacity.result()
        denied = {label: reading.result() for label, reading in ineligible.items()}
        denied["expired-mandate"] = expired.result()
    assert revised.mandate_review.joint_stage == tuple(oracle["reduced_joint"])
    assert revised.mandate_review.parties[1].max_service_slots == 39
    if out is not None:
        _write_json(out, "limited-native-read.json", revised)
    assert denied["expired-mandate"].mandate_review.parties[1].status == "expired"
    for label in ("wrong-party", "wrong-window"):
        assert denied[label].mandate_review.parties[1].status == "out_of_scope"
        assert "b:holder_compute_receipt_not_enrolled" in denied[label].mandate_review.reasons

    revoked = PolicyPackageMandate(
        record_type="withdrawal",
        mandate_id="grant-b-withdrawn",
        party_id="b",
        package_ref=base_ref,
        policy_ref=package.policy_ref,
        scope=source_request.legal_scope,
        issued_at=now,
        effective_from=start,
        withdraws_ref=b_grant,
    )
    revoked_ref = sign(persist_policy_package_mandate(store, revoked), party_keys["b"], "party-b")
    denied["withdrawn-mandate"] = compose(
        "withdrawn-mandate",
        original_trust,
        (revoked_ref,),
        predecessor=initial.result_ref,
        when=now + timedelta(seconds=1),
    )
    assert denied["withdrawn-mandate"].predecessor_ref == initial.result_ref
    assert denied["withdrawn-mandate"].mandate_review.parties[1].status == "withdrawn"

    initial_path = _write_json(tmp_path, "initial-ref.json", initial.result_ref)
    reader_paths = {}
    for party in holders:
        reader = PolicyPackageReaderRequest(
            package_ref=initial.result_ref,
            party_id=party,
            requested_at=now,
            expires_at=now + timedelta(minutes=30),
            nonce=f"cold-{party}",
        )
        ref = sign(
            persist_policy_package_reader_request(store, reader),
            party_keys[party],
            f"party-{party}",
        )
        reader_paths[party] = _write_json(tmp_path, f"reader-{party}.json", ref)

    def role_views() -> dict[str, subprocess.CompletedProcess[str]]:
        with ThreadPoolExecutor(max_workers=2) as separate_reads:
            responses = {
                party: separate_reads.submit(
                    cli, original_trust, "--read", initial_path, "--reader-request", str(path)
                )
                for party, path in reader_paths.items()
            }
            return {party: response.result() for party, response in responses.items()}

    second_view = {}
    for party, received in role_views().items():
        assert received.returncode == 0, received.stderr
        view = PolicyPackagePartyView.model_validate_json(received.stdout)
        assert view.result_ref == initial.result_ref
        assert view.joint_stage == ()
        assert view.basis_refs == tuple(source_request.legal_refs[part] for part in allowed[party])
        second_view[party] = view.model_dump(mode="json")

    use = b_profile.query.use
    event = SourceUseRevocation(
        grant_id=use.grant_id,
        grant_event_sha256=grant_digests[use.grant_id],
        holder=b_profile.holder,
        rights_revision=2,
        reason="source-use-withdrawn",
        issued_at=datetime.now(UTC),
    )
    revocation = SignedSourceUseRevocation(
        revocation=event, signature=authorities["b"].sign(event.signature_payload()).hex()
    )
    source_rights = SourceRightsJournal(
        roots["b"] / "rights.sqlite3", holder_keys={b_profile.holder: keys[b_profile.holder]}
    )
    assert source_rights.revoke(revocation) == rights.revoke(revocation)
    replay = cli(original_trust, "--read", initial_path)
    assert replay.returncode == 0, replay.stderr
    denied["withdrawn-holder-right"] = PolicyPackageMandatedRead.model_validate_json(replay.stdout)
    assert "b:source_grant_revoked" in denied["withdrawn-holder-right"].mandate_review.reasons
    for result in (revised, *denied.values()):
        assert result.mandate_review.joint_status == "limited"
        assert result.mandate_review.joint_stage == ()
        assert not result.mandate_review.separately_executable
    for party, scoped in role_views().items():
        if party == "a":
            assert scoped.returncode == 0, scoped.stderr
            surviving = PolicyPackagePartyView.model_validate_json(scoped.stdout)
            assert surviving.joint_stage == () and surviving.measures == allowed[party]
        else:
            assert scoped.returncode != 0
            assert "package_reader_party_mandate_not_current" in scoped.stderr

    if out is not None:
        _write_json(out, "signed-holder-revocation.json", revocation)
        (out / "witness.json").write_text(
            json.dumps(
                {
                    "native_intake": _RECEIVE,
                    "native_read": _COMPARE,
                    "worker_pids": worker_pids,
                    "holder_profiles": {
                        name: profile.model_dump(mode="json")
                        for name, (profile, _) in exchange.items()
                    },
                    "receipts": receipt_bytes,
                    "exact_receipt_refs": {
                        name: ref.model_dump(mode="json") for name, (_, ref) in exchange.items()
                    },
                    "independent_oracle": oracle,
                    "scoped_party_views": second_view,
                    "dependent_stage_controls": {
                        name: result.mandate_review.model_dump(mode="json")
                        for name, result in denied.items()
                    },
                    "raw_canary_disclosed": False,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
