from __future__ import annotations

import json

from tools.quality.validation.format_projection_inventory import inspect_projection


def _inspect(path: str, value: str) -> list[dict[str, object]]:
    return inspect_projection(path, value.encode("utf-8"))


def test_current_dataset_manifest_json_is_candidate_not_legacy() -> None:
    document = {
        "components": {
            "schemas": {
                "DatasetManifest": {
                    "type": "object",
                    "properties": {
                        "dataset_name": {"type": "string"},
                        "raw_hash": {"type": "string"},
                        "schema_version": {"const": "1.0"},
                    },
                }
            }
        }
    }

    findings = _inspect("schemas/dataset_manifest.schema.json", json.dumps(document))

    assert [(row["kind"], row["status"]) for row in findings] == [
        ("dataset_manifest_current_1_0", "candidate")
    ]


def test_statically_consumed_zod_schema_with_draft_aliases_is_legacy() -> None:
    source = """import { z } from "zod";
const datasetManifestSchema = z.object({
  datasetName: z.string(),
  rawHash: z.string(),
});
export function read(value: unknown) {
  return datasetManifestSchema.parse(value);
}
"""

    findings = _inspect("apps/runtime-dashboard/src/api/manifest.ts", source)

    assert len(findings) == 1
    assert findings[0]["kind"] == "dataset_manifest_0_9_alias"
    assert findings[0]["status"] == "legacy"
    assert findings[0]["line"] == 3


def test_typescript_alias_without_a_static_consumer_stays_candidate() -> None:
    source = """export type DatasetManifest = {
  datasetName: string;
  rawHash: string;
};
"""

    findings = _inspect("packages/runtime-api-client/types.ts", source)

    assert len(findings) == 1
    assert findings[0]["status"] == "candidate"
    assert "cross-file use is not established" in str(findings[0]["detail"])


def test_registered_forward_migrations_are_not_runtime_legacy() -> None:
    source = """
[[helper_binding]]
artifact = "dataset_manifest"
version_pairs = [["0.9", "1.0"]]

[[owner_route]]
artifact = "record_session"
version_pairs = [["1.0", "2.0"]]
"""

    findings = _inspect("ops/migrations/migration-contracts.toml", source)

    assert {(row["kind"], row["status"]) for row in findings} == {
        ("dataset_manifest_registered_migration", "migration_only"),
        ("record_session_registered_migration", "migration_only"),
    }


def test_record_session_v1_shape_is_historical_in_fixture_directory() -> None:
    fixture = {
        "RecordSession": {
            "session_id": "session-fixture",
            "recorded_at": "2026-12-01T00:00:00Z",
            "connector_datasets": [],
            "fixtures": [
                {
                    "status_code": 200,
                    "headers": {},
                    "body": "",
                    "captured_at": "2026-12-01T00:00:00Z",
                    "request_url": "https://example.invalid",
                    "request_method": "GET",
                    "request_hash": "sha256:fixture",
                    "connector_id": "connector",
                    "dataset_id": "dataset",
                }
            ],
        }
    }

    findings = _inspect("tests/fixtures/record-session-v1.json", json.dumps(fixture))

    assert len(findings) == 1
    assert findings[0]["kind"] == "record_session_v1_fixture"
    assert findings[0]["status"] == "historical"


def test_record_session_v2_shape_remains_candidate() -> None:
    fixture = {
        "RecordSession": {
            "fixtures": [
                {
                    "status_code": 200,
                    "headers": {},
                    "body": "",
                    "captured_at": "2026-12-01T00:00:00Z",
                    "request_url": "https://example.invalid",
                    "request_method": "GET",
                    "request_hash": "sha256:fixture",
                    "connector_id": "connector",
                    "dataset_id": "dataset",
                    "request_body_kind": "none",
                    "request_body": "",
                }
            ]
        }
    }

    findings = _inspect("src/polisyos/fabric/record_session.json", json.dumps(fixture))

    assert len(findings) == 1
    assert findings[0]["kind"] == "record_session_v2_fixture"
    assert findings[0]["status"] == "candidate"


def test_computed_js_loader_is_unresolved_but_literal_import_is_not() -> None:
    dynamic = _inspect(
        "apps/runtime-dashboard/src/api/format-loader.ts",
        "const module = await import(selectedFormat);",
    )
    literal = _inspect(
        "apps/runtime-dashboard/src/api/format-loader.ts",
        'const module = await import("./current-format.js");',
    )

    assert len(dynamic) == 1
    assert dynamic[0]["status"] == "unresolved_by_construction"
    assert literal == []


def test_invalid_json_and_non_utf8_bytes_remain_unresolved() -> None:
    malformed = _inspect("schemas/dataset_manifest.json", '{"DatasetManifest":')
    invalid_utf8 = inspect_projection("schemas/record_session.yaml", b"\xff")

    assert malformed[0]["status"] == "unresolved_by_construction"
    assert invalid_utf8[0]["status"] == "unresolved_by_construction"


def test_python_and_unselected_extensions_are_outside_this_selector() -> None:
    assert (
        inspect_projection(
            "src/polisyos/fabric/identity/manifest.py",
            b"class DatasetManifest:",
        )
        == []
    )
    assert inspect_projection("data/source.bin", b"datasetName rawHash") == []
