from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from tests._helpers.stand2_workload_manifest import build_stand2_workload_fixture
from tools.devx.workspace import (
    core_runtime_control_rehearsal as rehearsal,
)
from tools.devx.workspace import (
    core_runtime_long_soak,
)
from tools.quality.testing.runtime_workload import canonical_json_bytes
from tools.quality.testing.stand2_workload_manifest import (
    VerifiedWorkloadManifest,
    verify_workload_manifest,
)


def _verified_workload(root: Path) -> VerifiedWorkloadManifest:
    root.mkdir(parents=True, exist_ok=True)
    profile_root, source_root, digest = build_stand2_workload_fixture(root)
    return verify_workload_manifest(
        profile_root,
        profile_root / "runtime-workload-manifest.json",
        expected_digest=digest,
        source_root=source_root,
    )


def _manifest(runtime_workload: VerifiedWorkloadManifest) -> rehearsal.ControlRehearsalManifest:
    return rehearsal.build_control_rehearsal_manifest(
        runtime_workload=runtime_workload,
        schema_profile="rehearsal10",
        seed=1015,
        run_identity="block10-local-profile",
    )


def test_postgres_schema_inventory_counts_every_declared_table_from_one_list() -> None:
    """The exact relation inventory and empty-state counts share one table list."""

    expected = rehearsal._CONTROL_SCHEMA_TABLES
    new_tables = (
        "runtime_framing_proposal_heads",
        "runtime_framing_proposal_reservations",
    )
    assert all(name in expected for name in new_tables)
    assert len(expected) == len(set(expected))

    class Store:
        def __init__(self, names: tuple[str, ...]) -> None:
            self.names = names
            self.count_query: str | None = None

        def _fetchall(self, query: str, params: tuple[object, ...]) -> list[dict[str, object]]:
            assert params == ()
            if query.startswith("SELECT table_name FROM information_schema.tables"):
                return [{"table_name": name} for name in self.names]
            self.count_query = query
            return [{"table_name": name, "row_count": 0} for name in expected]

    store = Store(expected)
    counts = rehearsal._schema_control_counts(store)  # noqa: SLF001
    assert counts == dict.fromkeys(expected, 0)
    assert store.count_query is not None
    assert all(f"FROM {name}" in store.count_query for name in expected)


@pytest.mark.parametrize(
    "observed",
    [
        tuple(
            name
            for name in rehearsal._CONTROL_SCHEMA_TABLES
            if name != "runtime_framing_proposal_heads"
        ),
        (*rehearsal._CONTROL_SCHEMA_TABLES, "unexpected_relation"),
    ],
    ids=("missing-required-table", "unexpected-table"),
)
def test_postgres_schema_inventory_rejects_missing_and_unexpected_tables(
    observed: tuple[str, ...],
) -> None:
    """The inventory refuses both an incomplete schema and an unowned extra table."""

    class Store:
        def _fetchall(self, query: str, params: tuple[object, ...]) -> list[dict[str, object]]:
            assert params == ()
            assert query.startswith("SELECT table_name FROM information_schema.tables")
            return [{"table_name": name} for name in observed]

    with pytest.raises(
        rehearsal.ControlRehearsalInputError,
        match="control_schema_table_set_mismatch",
    ):
        rehearsal._schema_control_counts(Store())  # noqa: SLF001


def test_manifest_generation_repeats_operation_ids_and_binds_inputs(tmp_path: Path) -> None:
    runtime_workload = _verified_workload(tmp_path / "first")
    first = _manifest(runtime_workload)
    repeated = _manifest(runtime_workload)

    assert first == repeated
    assert first.runtime_manifest_digest == runtime_workload.workload_digest
    assert first.runtime_profile_root == runtime_workload.manifest_path.parent
    assert first.execution_profile == "dev"
    assert first.manifest_digest == repeated.manifest_digest
    assert [item.label for item in first.operations] == [
        "empty_selection_no_dispatch",
        "checkpoint_commit_reply_loss",
        "cancelled_stale_attempt_refusal",
    ]
    assert len({item.operation_id for item in first.operations}) == 3
    assert first.operation("cancelled_stale_attempt_refusal").job_id is not None
    assert first.operation("empty_selection_no_dispatch").job_id is None
    assert first.manifest_digest.startswith("sha256:")

    changed = rehearsal.build_control_rehearsal_manifest(
        runtime_workload=runtime_workload,
        schema_profile="rehearsal10",
        seed=1016,
        run_identity="block10-local-profile",
    )
    assert changed.manifest_digest != first.manifest_digest
    changed_profile = rehearsal.build_control_rehearsal_manifest(
        runtime_workload=runtime_workload,
        schema_profile="rehearsal10",
        execution_profile="research",
        seed=1015,
        run_identity="block10-local-profile",
    )
    assert changed_profile.operation("checkpoint_commit_reply_loss").operation_id != (
        first.operation("checkpoint_commit_reply_loss").operation_id
    )
    assert changed.operation("cancelled_stale_attempt_refusal").operation_id != (
        first.operation("cancelled_stale_attempt_refusal").operation_id
    )
    other_workload = _verified_workload(tmp_path / "different")
    changed_workload = _manifest(other_workload)
    assert changed_workload.runtime_manifest_digest != first.runtime_manifest_digest
    assert changed_workload.operation("checkpoint_commit_reply_loss").operation_id != (
        first.operation("checkpoint_commit_reply_loss").operation_id
    )


def test_rehearsal_reverifies_workload_profile_before_database_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime_workload = _verified_workload(tmp_path / "profile")
    source_root = runtime_workload.profile_path.parent.parent / "checkout"
    monkeypatch.setattr(rehearsal, "_runtime_workload_source_root", lambda: source_root)
    manifest = _manifest(runtime_workload)
    verified_without_database = rehearsal.run_postgres_control_rehearsal(
        manifest,
        cas_root=tmp_path / "valid-cas",
        environment={},
    )
    assert verified_without_database["error_code"] == "disposable_postgres_dsn_missing"
    manifest_path = runtime_workload.manifest_path
    envelope = json.loads(manifest_path.read_text(encoding="utf-8"))
    envelope["workload_digest"] = "sha256:" + "0" * 64
    manifest_path.write_bytes(canonical_json_bytes(envelope) + b"\n")

    corrupt_profile = rehearsal.run_postgres_control_rehearsal(
        manifest,
        cas_root=tmp_path / "corrupt-cas",
        environment={},
    )
    assert corrupt_profile["status"] == "not_established"
    assert corrupt_profile["error_code"] == "runtime_workload_manifest_unverified"
    assert corrupt_profile["inputs_read"][0]["status"] == "refused"


def test_manifest_builder_rejects_digest_string_as_workload_evidence() -> None:
    with pytest.raises(
        rehearsal.ControlRehearsalInputError,
        match="verified_runtime_workload_manifest_required",
    ):
        rehearsal.build_control_rehearsal_manifest(
            runtime_workload="sha256:" + "b" * 64,  # type: ignore[arg-type]
            schema_profile="rehearsal10",
            seed=1015,
            run_identity="block10-local-profile",
        )


def test_long_soak_rehearsal_cli_requires_manifest_profile_artifact() -> None:
    parser = core_runtime_long_soak._build_parser()  # noqa: SLF001
    args = parser.parse_args(
        [
            "--postgres-control-rehearsal",
            "--source-revision",
            "a" * 40,
            "--runtime-profile-root",
            "profile-root",
            "--expected-runtime-manifest-digest",
            "sha256:" + "b" * 64,
            "--schema-profile",
            "rehearsal10",
            "--run-identity",
            "profile-contract-test",
        ]
    )
    assert args.runtime_profile_root == Path("profile-root")
    assert args.expected_runtime_manifest_digest == "sha256:" + "b" * 64

    with pytest.raises(SystemExit) as rejected:
        parser.parse_args(
            ["--postgres-control-rehearsal", "--runtime-manifest-digest", "sha256:" + "c" * 64]
        )
    assert rejected.value.code == 2


def test_rehearsal_cas_root_rejects_reuse_and_path_aliases(tmp_path) -> None:
    parent = tmp_path / "artifacts"
    parent.mkdir()
    requested = parent / "run-cas"

    canonical = rehearsal.validate_new_rehearsal_cas_root(requested)
    assert canonical == requested.absolute()
    created = rehearsal.create_new_rehearsal_cas_root(canonical)
    assert created.is_dir()

    try:
        rehearsal.validate_new_rehearsal_cas_root(created)
    except rehearsal.ControlRehearsalInputError:
        pass
    else:
        raise AssertionError("an existing CAS root was accepted")

    alias = tmp_path / "artifacts-alias"
    alias.symlink_to(parent, target_is_directory=True)
    try:
        rehearsal.validate_new_rehearsal_cas_root(alias / "another-run")
    except rehearsal.ControlRehearsalInputError:
        pass
    else:
        raise AssertionError("a symlinked CAS parent was accepted")


def test_postgres_scope_requires_matching_local_test_profile() -> None:
    scope = rehearsal.validate_postgres_scope(
        database_name="test10_runtime",
        schema_name="rehearsal10",
        server_version_num=160004,
        server_address="127.0.0.1",
        expected_schema="rehearsal10",
    )
    assert scope.server_major == 16
    assert scope.local_server is True

    for values in (
        {
            "database_name": "policyos_prod",
            "schema_name": "rehearsal10",
            "server_version_num": 160004,
            "server_address": "127.0.0.1",
            "expected_schema": "rehearsal10",
        },
        {
            "database_name": "test10_runtime",
            "schema_name": "public",
            "server_version_num": 160004,
            "server_address": "127.0.0.1",
            "expected_schema": "public",
        },
        {
            "database_name": "test10_runtime",
            "schema_name": "rehearsal10",
            "server_version_num": 170001,
            "server_address": "127.0.0.1",
            "expected_schema": "rehearsal10",
        },
        {
            "database_name": "test10_runtime",
            "schema_name": "rehearsal10",
            "server_version_num": 160004,
            "server_address": "203.0.113.20",
            "expected_schema": "rehearsal10",
        },
    ):
        try:
            rehearsal.validate_postgres_scope(**values)
        except rehearsal.ControlRehearsalInputError:
            pass
        else:
            raise AssertionError(f"unsafe database scope was accepted: {values}")


def test_reply_loss_requires_matching_sql_cas_and_worker_receipts() -> None:
    checkpoint_id = "sha256:" + "c" * 64
    checkpoint_sha256 = checkpoint_id
    manifest_profile = "sha256:" + "d" * 64
    job_id = "job-runtime-rehearsal-fixture"
    worker_id = "control-rehearsal-fixture"
    run_id = "R_control_fixture"
    payload_ref = "sha256:" + "e" * 64
    operation_id = "f" * 64
    manifest_digest = "sha256:" + "9" * 64
    readback = {
        "process_exit_code": 73,
        "reply_fault_injected": True,
        "reply_received": False,
        "handler_start_count": 1,
        "expected_payload_ref": payload_ref,
        "expected_worker_id": worker_id,
        "expected_run_id": run_id,
        "expected_execution_profile": "dev",
        "empty_selection_observed": True,
        "empty_selection_dispatch_count": 0,
        "empty_selection_worker_state": "idle",
        "empty_selection_active_job_id": None,
        "heartbeat": {
            "lost": True,
            "samples": [
                {"active_job_id": job_id, "heartbeat_at": "2026-12-17T00:00:00+00:00"},
                {"active_job_id": job_id, "heartbeat_at": "2026-12-17T00:00:00.500000+00:00"},
            ],
        },
        "expected_job_id": job_id,
        "expected_operation_id": operation_id,
        "expected_manifest_digest": manifest_digest,
        "sql_table_delta": rehearsal._EXPECTED_SQL_TABLE_DELTA,
        "cas_selected_count": 2,
        "input_payload_readback": {"status": "verified", "artifact_ref": payload_ref},
        "sql_readback": {
            "job_id": job_id,
            "run_id": run_id,
            "state": "completed",
            "profile": "dev",
            "attempt": 1,
            "lease_owner": None,
            "payload_ref": payload_ref,
            "accepted_job_ids": [job_id],
            "terminal_job_ids": [job_id],
            "event_types": ["job_created", "job_running", "job_completed"],
            "event_payloads": {
                "job_running": {"attempt": 1, "lease_owner": worker_id},
                "job_completed": {"attempt": 1, "lease_owner": worker_id},
            },
            "outbox_topics": [
                "control.job.created",
                "control.job.running",
                "control.job.completed",
            ],
            "receipt": {
                "schema_version": rehearsal.CONTROL_RECEIPT_SCHEMA,
                "operation_id": operation_id,
                "manifest_digest": manifest_digest,
                "lease_attempt": 1,
                "checkpoint_ref": {
                    "artifact_id": checkpoint_id,
                    "manifest_profile_sha256": manifest_profile,
                },
                "checkpoint_sha256": checkpoint_sha256,
            },
        },
        "cas_readback": {
            "status": "verified",
            "checkpoint_ref": checkpoint_id,
            "manifest_profile_sha256": manifest_profile,
            "run_id": run_id,
            "operation_ids": [operation_id],
            "workflow_manifest_digest": manifest_digest,
            "checkpoint_sha256": checkpoint_sha256,
        },
    }

    readback["sql_readback"]["outbox_receipt"] = dict(readback["sql_readback"]["receipt"])
    assert rehearsal.classify_control_rehearsal(readback) == "verified_after_reply_loss"
    for version in (None, "wrong.v1"):
        inconsistent = deepcopy(readback)
        for field in ("receipt", "outbox_receipt"):
            record = inconsistent["sql_readback"][field]
            if version is None:
                record.pop("schema_version")
            else:
                record["schema_version"] = version
        assert rehearsal.classify_control_rehearsal(inconsistent) == "recovery_required"
    for missing in ("empty_selection_worker_state", "empty_selection_active_job_id"):
        incomplete = {k: v for k, v in readback.items() if k != missing}
        assert rehearsal.classify_control_rehearsal(incomplete) == "recovery_required"
    for key in ("manifest_profile_sha256", "run_id", "operation_ids", "workflow_manifest_digest"):
        swapped = {**readback, "cas_readback": {**readback["cas_readback"], key: None}}
        assert rehearsal.classify_control_rehearsal(swapped) == "recovery_required"
    missing_outbox = {
        **readback,
        "sql_readback": {**readback["sql_readback"], "outbox_receipt": None},
    }
    assert rehearsal.classify_control_rehearsal(missing_outbox) == "recovery_required"
    mismatched = {**readback, "sql_readback": dict(readback["sql_readback"])}
    mismatched["sql_readback"]["receipt"] = {
        **readback["sql_readback"]["receipt"],
        "checkpoint_ref": {"artifact_id": "sha256:" + "0" * 64},
    }
    assert rehearsal.classify_control_rehearsal(mismatched) == "recovery_required"

    changed_counts = {**readback, "sql_table_delta": dict(readback["sql_table_delta"])}
    changed_counts["sql_table_delta"]["control_jobs"] += 1
    assert rehearsal.classify_control_rehearsal(changed_counts) == "recovery_required"
    for table_name in (
        "runtime_framing_proposal_heads",
        "runtime_framing_proposal_reservations",
    ):
        changed_counts = {**readback, "sql_table_delta": dict(readback["sql_table_delta"])}
        changed_counts["sql_table_delta"][table_name] = 1
        assert rehearsal.classify_control_rehearsal(changed_counts) == "recovery_required"

    missing_terminal_id = {**readback, "sql_readback": dict(readback["sql_readback"])}
    missing_terminal_id["sql_readback"]["terminal_job_ids"] = []
    assert rehearsal.classify_control_rehearsal(missing_terminal_id) == "recovery_required"

    missing_heartbeat = {**readback, "heartbeat": {"lost": False, "samples": []}}
    assert rehearsal.classify_control_rehearsal(missing_heartbeat) == "recovery_required"
