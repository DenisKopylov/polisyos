from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
_DS19_COLLABORATION_UNITS = {
    "feature-collaboration",
    "transport-rest-collaboration",
    "transport-ws-collaboration",
}


def _paths_match(caller_path: str, contract_path: str) -> bool:
    caller_segments = caller_path.strip("/").split("/")
    contract_segments = contract_path.strip("/").split("/")
    if len(caller_segments) != len(contract_segments):
        return False
    return all(
        caller == contract
        or (caller.startswith("{") and caller.endswith("}"))
        or (contract.startswith("{") and contract.endswith("}"))
        for caller, contract in zip(caller_segments, contract_segments, strict=True)
    )


def _normalize_template_path(path: str) -> str:
    return re.sub(r"\$\{[^}]+\}", "{dynamic}", path.split("?", 1)[0])


def _typed_client_calls(sources: list[Path]) -> list[tuple[str, str, Path]]:
    """Resolve each bound constant and conditional path in the typed client calls."""
    result = subprocess.run(
        ["node", str(Path(__file__).with_name("dashboard_client_paths.mjs"))],
        cwd=REPO_ROOT / "apps/runtime-dashboard",
        input=json.dumps([str(path) for path in sorted(sources)]),
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [(method, route, Path(source)) for method, route, source in json.loads(result.stdout)]


def _dashboard_runtime_transports() -> tuple[set[tuple[str, str, str]], set[tuple[str, str, str]]]:
    source_root = REPO_ROOT / "apps" / "runtime-dashboard" / "src"
    transports: set[tuple[str, str, str]] = set()
    client_sources: list[Path] = []
    url_pattern = re.compile(r'buildRuntimeApiUrl\(\s*["`]([^"`]+)["`]')
    raw_fetch_pattern = re.compile(
        r'fetch\(\s*(["`])(/api/v1/.+?)\1\s*(?:,\s*\{(?P<options>.*?)\})?\s*\)',
        re.DOTALL,
    )
    channel_pattern = re.compile(
        r'buildRuntime(?:Stream|WebSocket)Url\(\s*(["`])(/api/v1/.+?)\1',
        re.DOTALL,
    )
    method_pattern = re.compile(r'method:\s*["\'](GET|POST|PUT|PATCH|DELETE)["\']')

    for path in source_root.rglob("*"):
        if path.suffix not in {".ts", ".tsx"}:
            continue
        if ".test." in path.name or ".spec." in path.name or "src/test" in path.as_posix():
            continue
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(REPO_ROOT).as_posix()
        if "runtimeApiClient" in text:
            client_sources.append(path)
        for match in url_pattern.finditer(text):
            transports.add(("GET", _normalize_template_path(match.group(1)), relative))
        for match in raw_fetch_pattern.finditer(text):
            options = match.group("options") or ""
            method_match = method_pattern.search(options)
            method = method_match.group(1) if method_match else "GET"
            transports.add((method, _normalize_template_path(match.group(2)), relative))
        for match in channel_pattern.finditer(text):
            transports.add(("CHANNEL", _normalize_template_path(match.group(2)), relative))
    typed = {
        (method, route, source.relative_to(REPO_ROOT).as_posix())
        for method, route, source in _typed_client_calls(client_sources)
    }
    return typed, transports


def _canonical_ds19_collaboration_register_is_present(repo_root: Path) -> bool:
    register_path = (
        repo_root / "architecture" / "atlas_surfaces" / "frontend-disposition-register.json"
    )
    if not register_path.is_file():
        return False

    register = json.loads(register_path.read_text(encoding="utf-8"))
    assert register["register_id"] == "atlas-ds19-frontend-disposition"
    assert (
        "deleting server endpoints from a frontend-only decision"
        in register["authority"]["may_not_use_for"]
    )
    entries = {
        entry["unit_id"]: entry
        for entry in register["entries"]
        if entry.get("unit_id") in _DS19_COLLABORATION_UNITS
    }
    assert set(entries) == _DS19_COLLABORATION_UNITS
    for entry in entries.values():
        assert entry["disposition"] == "deleted"
        assert entry["strangle_status"] == "strangled"
        assert entry["owner_slice"] == "DS19"
        assert entry["decision_date"] == "2026-07-17"
    return True


def _assert_transport_residual_is_governed(
    unresolved: set[tuple[str, str, str]],
    *,
    ds19_register_present: bool,
) -> None:
    if ds19_register_present:
        assert not unresolved
        return

    assert unresolved
    assert all(
        (path.startswith("/api/v1/collaboration/") and "/features/collaboration/" in f"/{source}")
        or (
            path == "/api/v1/collaboration/live"
            and source.endswith("/app/realtime/websocketTransport.ts")
        )
        for _method, path, source in unresolved
    )


def _ds19_collaboration_integration_state(
    repo_root: Path,
    unresolved: set[tuple[str, str, str]],
) -> str:
    register_present = _canonical_ds19_collaboration_register_is_present(repo_root)
    _assert_transport_residual_is_governed(
        unresolved,
        ds19_register_present=register_present,
    )
    if register_present:
        return "integrated_zero_residual"
    return "pre_merge_collaboration_residual"


@pytest.fixture(scope="module")
def lane12_generated_runtime_client(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Produce the selected client without overwriting the tracked output family."""
    tmp_path = tmp_path_factory.mktemp("lane12-runtime-client")
    result = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "packages/runtime-api-client/scripts/generate-runtime-api-client.sh"),
            "--openapi",
            str(REPO_ROOT / "schemas/runtime_api_v1.openapi.json"),
            "--output-root",
            str(tmp_path),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return tmp_path / "packages/runtime-api-client/canonicalRuntimeApiClient.js"


def _observe_generated_client_calls(
    generated_client: Path,
    *,
    base_url: str,
    calls: dict[str, dict[str, object]],
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return public client observations alongside the actual HTTP envelopes."""
    script = """
import { createHash } from "node:crypto";
const { RuntimeApiClient } = await import(process.env.POLISYOS_TEST_CLIENT);
const input = JSON.parse(process.env.POLISYOS_TEST_HTTP_CASES);
const digest = (bytes) => createHash("sha256").update(bytes).digest("hex");
const observations = {};
for (const [name, call] of Object.entries(input.calls)) {
  const observation = {};
  const client = new RuntimeApiClient({
    baseUrl: input.baseUrl,
    headers: { ...input.headers, ...call.headers },
    fetchImpl: async (url, init) => {
      const headers = new Headers(init.headers);
      if (call.mutation === "drop-authorization") headers.delete("authorization");
      observation.request = {
        url, method: init.method, headers: Object.fromEntries(headers), body: init.body ?? null,
      };
      const response = await fetch(url, { ...init, headers, signal: AbortSignal.timeout(20_000) });
      const bytes = new Uint8Array(await response.clone().arrayBuffer());
      const contentType = response.headers.get("content-type") ?? "";
      observation.response = {
        status: response.status,
        headers: Object.fromEntries(response.headers),
        sha256: digest(bytes),
        json: contentType.includes("json") ? JSON.parse(new TextDecoder().decode(bytes)) : null,
      };
      if (call.mutation === "change-response-status") {
        return new Response(bytes, { status: 409, headers: response.headers });
      }
      if (call.mutation === "change-binary-byte") {
        bytes[0] ^= 1;
        return new Response(bytes, { status: response.status, headers: response.headers });
      }
      return response;
    },
  });
  try {
    const value = await client[call.operation](call.params);
    observation.value = value instanceof ArrayBuffer
      ? { bytes: value.byteLength, sha256: digest(Buffer.from(value)) }
      : value;
  } catch (error) {
    observation.error = String(error.message);
  }
  observations[name] = observation;
}
console.log(JSON.stringify(observations));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=REPO_ROOT,
        env={
            **os.environ,
            "POLISYOS_TEST_CLIENT": generated_client.as_uri(),
            "POLISYOS_TEST_HTTP_CASES": json.dumps(
                {"baseUrl": base_url, "calls": calls, "headers": headers or {}}
            ),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_generated_runtime_api_client_job_status_contract_hits_runtime_control_service(
    tmp_path: Path,
    unused_tcp_port: int,
    monkeypatch: pytest.MonkeyPatch,
    lane12_generated_runtime_client: Path,
) -> None:
    from _helpers.runtime_http import build_runtime_api_env, close_runtime_api_env

    from polisyos.core.artifacts import artifact_manifest_profile_sha256
    from polisyos.core.artifacts.store import FileSystemCAS
    from tests.integration.runtime_quality.test_generic_n4_child_profile_set_served import (
        _serve_runtime_api_over_tcp,
    )

    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    env = build_runtime_api_env(tmp_path, include_test_client=False)
    try:
        store = FileSystemCAS(env["cas_root"])
        binary_id = env["binary_artifact_id"]
        binary_profile = artifact_manifest_profile_sha256(store.get_manifest(binary_id))
        binary = {
            "operation": "downloadArtifactContent",
            "params": {"artifact_id": binary_id, "manifest_profile_sha256": binary_profile},
            "headers": {"Accept": "application/octet-stream"},
        }
        with _serve_runtime_api_over_tcp(env["app"], port=unused_tcp_port) as transport:
            launch = transport.post(
                "/api/v1/control/runs",
                json={
                    "mode": "workflow",
                    "data_source": {"data_snapshot_ref": env["root_artifact_id"]},
                    "params": {"seed": 5},
                },
            )
            assert launch.status_code == 200, launch.text
            job_id = launch.json()["job_id"]
            job = {"operation": "getControlJobStatus", "params": {"job_id": job_id}}
            reports = _observe_generated_client_calls(
                lane12_generated_runtime_client,
                base_url=str(transport.base_url),
                calls={
                    "status": job,
                    "missing_job": {**job, "params": {"job_id": "missing-cli12-job"}},
                    "changed_status": {**job, "mutation": "change-response-status"},
                    "binary": binary,
                    "changed_binary": {**binary, "mutation": "change-binary-byte"},
                },
            )
    finally:
        close_runtime_api_env(env)

    observed = reports["status"]
    assert observed["request"]["method"] == "GET"
    assert urlparse(observed["request"]["url"]).path == f"/api/v1/control/jobs/{job_id}"
    assert observed["response"]["status"] == 200
    assert observed["response"]["headers"]["x-api-version"] == "1"
    assert observed["value"] == observed["response"]["json"]
    assert observed["value"]["job_id"] == job_id
    assert observed["value"]["kind"] == "workflow_run"
    assert observed["value"]["effective_execution_profile"] == "dev"
    missing = reports["missing_job"]
    assert missing["response"]["status"] == 404
    assert missing["response"]["json"]["code"] == "not_found"
    assert "Runtime API request failed: 404" in missing["error"]
    changed = reports["changed_status"]
    assert changed["response"]["status"] == 200
    assert "Runtime API request failed: 409" in changed["error"]
    assert "value" not in changed

    expected_bytes = b"x" * 5000
    expected_sha = hashlib.sha256(expected_bytes).hexdigest()
    binary_read = reports["binary"]
    assert binary_read["request"]["headers"]["accept"] == "application/octet-stream"
    assert binary_read["response"]["status"] == 200, binary_read["response"]["json"]
    assert binary_read["response"]["headers"]["content-type"] == "application/octet-stream"
    assert binary_read["response"]["headers"]["content-disposition"].startswith("attachment;")
    assert binary_read["response"]["sha256"] == expected_sha
    assert binary_read["value"] == {"bytes": len(expected_bytes), "sha256": expected_sha}
    changed = reports["changed_binary"]
    assert changed["response"]["sha256"] == expected_sha
    corrupted = bytes([expected_bytes[0] ^ 1]) + expected_bytes[1:]
    assert changed["value"] == {
        "bytes": len(corrupted),
        "sha256": hashlib.sha256(corrupted).hexdigest(),
    }


def test_generated_runtime_client_replays_scoped_resource_and_post(
    tmp_path: Path,
    unused_tcp_port: int,
    monkeypatch: pytest.MonkeyPatch,
    lane12_generated_runtime_client: Path,
) -> None:
    from _helpers.runtime_http import (
        _record_fixture_view_owner,
        build_runtime_api_env,
        close_runtime_api_env,
    )

    from polisyos.core.artifacts import artifact_manifest_profile_sha256
    from polisyos.core.artifacts.store import FileSystemCAS
    from polisyos.core.security.identity import PolicyOSRole
    from polisyos.runtime.http.permissions import RuntimePermission
    from tests.integration.runtime_quality.test_generic_n4_child_profile_set_served import (
        _serve_runtime_api_over_tcp,
    )
    from tests.unit.runtime.http.test_runtime_api_authz import (
        _align_decision_packet_owner,
        _build_secure_client,
        _CaptureOPA,
        _claims,
    )

    monkeypatch.setenv("POLISYOS_CONTROL_WORKER_BACKEND", "external")
    env = build_runtime_api_env(tmp_path, include_test_client=False)
    secure = None
    try:
        opa = _CaptureOPA()
        secure, cell, provider = _build_secure_client(env, opa_client=opa, claims_by_token={})
        provider.put_claim(
            "cli12-fixture-owner",
            _claims(
                tenant_id=env["tenant_a"],
                cell_id=cell.cell_id,
                jti="cli12-native-owner",
                roles=frozenset({PolicyOSRole.ADMIN}),
            ),
        )
        _align_decision_packet_owner(env, cell_id=cell.cell_id)
        store = FileSystemCAS(env["cas_root"])
        packet_id = env["decision_packet_artifact_id"]
        packet_profile = artifact_manifest_profile_sha256(store.get_manifest(packet_id))
        binary_id = env["binary_artifact_id"]
        binary_manifest = store.get_manifest(binary_id)
        binary_profile = artifact_manifest_profile_sha256(binary_manifest)
        assert binary_manifest.authority is not None
        envelope_id = binary_manifest.authority.authority_envelope_ref
        envelope_profile = binary_manifest.authority.authority_envelope_manifest_profile_sha256
        assert envelope_id and envelope_profile
        byte_fixture_owner = {
            "tenant_id": env["tenant_a"],
            "cell_id": cell.cell_id,
            "writer": "tests.generated_runtime_client.binary",
        }
        store.record_artifact_owner(binary_id, **byte_fixture_owner)
        _record_fixture_view_owner(store, binary_id, binary_profile, **byte_fixture_owner)
        store.record_artifact_owner(envelope_id, **byte_fixture_owner)
        _record_fixture_view_owner(store, envelope_id, envelope_profile, **byte_fixture_owner)

        packet = {
            "operation": "getArtifactManifest",
            "params": {"artifact_id": packet_id, "manifest_profile_sha256": packet_profile},
        }
        download = {
            "operation": "downloadArtifactContent",
            "params": {"artifact_id": binary_id, "manifest_profile_sha256": binary_profile},
            "headers": {"Accept": "application/octet-stream"},
        }
        with _serve_runtime_api_over_tcp(secure.app, port=unused_tcp_port) as transport:
            reports = _observe_generated_client_calls(
                lane12_generated_runtime_client,
                base_url=str(transport.base_url),
                headers={
                    "Authorization": "Bearer cli12-fixture-owner",
                    "X-Tenant-ID": env["tenant_a"],
                },
                calls={
                    "owned": packet,
                    "batch": {
                        "operation": "getArtifactBatch",
                        "params": {"body": {"artifact_ids": [packet_id]}},
                    },
                    "denied": {**packet, "headers": {"X-Tenant-ID": env["tenant_b"]}},
                    "missing": {
                        "operation": "getArtifactManifest",
                        "params": {"artifact_id": "sha256:" + "f" * 64},
                    },
                    "wrong_view": {
                        **packet,
                        "params": {
                            "artifact_id": packet_id,
                            "manifest_profile_sha256": binary_profile,
                        },
                    },
                    "dropped_header": {**packet, "mutation": "drop-authorization"},
                    "download": download,
                    "download_missing_authority": {**download, "mutation": "drop-authorization"},
                    "download_wrong_view": {
                        **download,
                        "params": {
                            "artifact_id": binary_id,
                            "manifest_profile_sha256": packet_profile,
                        },
                    },
                },
            )
    finally:
        if secure is not None:
            secure.close()
        close_runtime_api_env(env)

    owned = reports["owned"]
    assert owned["response"]["status"] == 200
    assert (
        f'?manifest_profile_sha256={quote(packet_profile, safe="")}>; rel="self"'
        in owned["response"]["headers"]["link"]
    )
    assert parse_qs(urlparse(owned["request"]["url"]).query) == {
        "manifest_profile_sha256": [packet_profile]
    }
    assert owned["value"] == owned["response"]["json"]
    assert owned["value"]["artifact"]["artifact_id"] == packet_id
    assert owned["value"]["artifact"]["manifest_profile_sha256"] == packet_profile

    batch = reports["batch"]
    assert batch["request"]["method"] == "POST"
    assert urlparse(batch["request"]["url"]).path == "/api/v1/artifacts/batch"
    assert json.loads(batch["request"]["body"]) == {"artifact_ids": [packet_id]}
    assert batch["request"]["headers"]["content-type"] == "application/json"
    assert batch["response"]["status"] == 200
    assert batch["value"] == batch["response"]["json"]
    assert [artifact["artifact_id"] for artifact in batch["value"]["artifacts"]] == [packet_id]
    assert any(
        getattr(checked, "action_permission", None) is RuntimePermission.ARTIFACTS_BATCH_READ
        for checked in opa.inputs
    )
    negative_controls = {
        "denied": (403, "tenant_binding_mismatch"),
        "missing": (403, "artifact_tenant_unscoped"),
        "wrong_view": (404, "artifact_manifest_profile_not_found"),
        "dropped_header": (401, "missing_bearer_token"),
    }
    assert {
        label: (reports[label]["response"]["status"], reports[label]["response"]["json"]["code"])
        for label in negative_controls
    } == negative_controls
    for label, (status, code) in negative_controls.items():
        row = reports[label]
        assert f"Runtime API request failed: {status}" in row["error"]
        assert code in row["error"]
        assert "value" not in row
    assert "authorization" not in reports["dropped_header"]["request"]["headers"]

    binary = reports["download"]
    request_url = urlparse(binary["request"]["url"])
    assert request_url.path == f"/api/v1/artifacts/{quote(binary_id, safe='')}/download"
    assert parse_qs(request_url.query) == {"manifest_profile_sha256": [binary_profile]}
    assert binary["response"]["status"] == 200, binary["response"]["json"]
    assert binary["response"]["headers"]["content-type"] == "application/octet-stream"
    assert binary["response"]["headers"]["content-disposition"].startswith("attachment;")
    assert binary["value"] == {"bytes": 5000, "sha256": hashlib.sha256(b"x" * 5000).hexdigest()}
    for label, status, code in (
        ("download_missing_authority", 401, "missing_bearer_token"),
        ("download_wrong_view", 404, "artifact_manifest_profile_not_found"),
    ):
        observed = reports[label]
        assert observed["response"]["status"] == status
        assert observed["response"]["json"]["code"] == code
        assert "value" not in observed


def _openapi_operations() -> set[tuple[str, str]]:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )
    return {
        (method.upper(), path)
        for path, path_item in spec["paths"].items()
        for method in path_item
        if method.upper() in {"GET", "POST", "PUT", "PATCH", "DELETE"}
    }


def _undeclared_client_calls(
    typed: set[tuple[str, str, str]], openapi_operations: set[tuple[str, str]]
) -> set[tuple[str, str, str]]:
    # The typed client uses exact OpenAPI templates, including parameter names.
    return {
        (method, path, source)
        for method, path, source in typed
        if (method, path) not in openapi_operations
    }


def test_client_route_resolution_preserves_shadowed_and_conditional_targets(tmp_path: Path) -> None:
    """A changed prefix must surface even with the same method and suffix."""
    source = tmp_path / "calls.ts"
    source.write_text(
        'const base = "/api/v1/evidence/source-claims";\n'
        "runtimeApiClient.use({});\n"
        'runtimeApiClient["GET"](base);\n'
        "function nested() {\n"
        '  const base = flag ? "/api/v1/control/policy-revisions/{run_id}" '
        ': "/api/v1/control/policy-revisionz/{run_id}";\n'
        "  runtimeApiClient.POST(`${base}/confirm`);\n"
        "}\n",
        encoding="utf-8",
    )
    calls = _typed_client_calls([source])
    assert calls == [
        ("GET", "/api/v1/evidence/source-claims", source),
        ("POST", "/api/v1/control/policy-revisions/{run_id}/confirm", source),
        ("POST", "/api/v1/control/policy-revisionz/{run_id}/confirm", source),
    ]
    typed = {(method, path, file.name) for method, path, file in calls}
    residual = _undeclared_client_calls(typed, _openapi_operations())
    assert residual == {("POST", "/api/v1/control/policy-revisionz/{run_id}/confirm", source.name)}
    with pytest.raises(AssertionError):
        _assert_transport_residual_is_governed(residual, ds19_register_present=True)
    source.write_text("runtimeApiClient.GET(unknownPath);", encoding="utf-8")
    with pytest.raises(AssertionError, match="Unresolved client route"):
        _typed_client_calls([source])


def test_every_runtime_client_transport_has_openapi_or_governed_channel_contract() -> None:
    from polisyos.runtime.http.services.governed_projections import CHANNEL_REGISTRY

    openapi_operations = _openapi_operations()
    channel_paths = {entry.path_template for entry in CHANNEL_REGISTRY}
    typed, transports = _dashboard_runtime_transports()
    assert typed
    unresolved = _undeclared_client_calls(typed, openapi_operations)

    for method, path, source in transports:
        if method == "CHANNEL":
            matched = any(_paths_match(path, contract_path) for contract_path in channel_paths)
        else:
            matched = any(
                method == contract_method and _paths_match(path, contract_path)
                for contract_method, contract_path in openapi_operations
            )
        if not matched:
            unresolved.add((method, path, source))

    integration_state = _ds19_collaboration_integration_state(REPO_ROOT, unresolved)
    if unresolved:
        assert integration_state == "pre_merge_collaboration_residual"
    else:
        assert integration_state == "integrated_zero_residual"


def test_ds19_integration_requires_register_and_zero_callers(
    tmp_path: Path,
) -> None:
    register_path = (
        tmp_path / "architecture" / "atlas_surfaces" / "frontend-disposition-register.json"
    )
    register_path.parent.mkdir(parents=True)
    register_path.write_text(
        json.dumps(
            {
                "register_id": "atlas-ds19-frontend-disposition",
                "authority": {
                    "may_not_use_for": ["deleting server endpoints from a frontend-only decision"]
                },
                "entries": [
                    {
                        "unit_id": unit_id,
                        "disposition": "deleted",
                        "strangle_status": "strangled",
                        "owner_slice": "DS19",
                        "decision_date": "2026-07-17",
                    }
                    for unit_id in _DS19_COLLABORATION_UNITS
                ],
            }
        ),
        encoding="utf-8",
    )

    residual = {
        (
            "GET",
            "/api/v1/collaboration/{dynamic}/comments",
            "apps/runtime-dashboard/src/features/collaboration/hooks/useComments.ts",
        )
    }

    with pytest.raises(AssertionError):
        _ds19_collaboration_integration_state(tmp_path, residual)

    register_path.unlink()
    with pytest.raises(AssertionError):
        _ds19_collaboration_integration_state(tmp_path, set())


def test_reference_shell_executes_shared_generated_client_proof() -> None:
    shell_root = REPO_ROOT / "apps" / "runtime-reference-shell"
    shell_source = (shell_root / "app.js").read_text(encoding="utf-8")

    assert "../../packages/runtime-api-client/canonicalRuntimeApiClient.js" in shell_source
    assert 'from "./governedProjectionProof.js"' in shell_source
    assert "await checkGovernedProjectionCatalogAvailability(client)" in shell_source
    assert "runtime-dashboard/src/api/types" not in shell_source
    assert "runtime-dashboard/src/api/client" not in shell_source

    result = subprocess.run(
        ["node", "--test", "governedProjectionProof.test.mjs"],
        cwd=shell_root,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_committed_openapi_preserves_lex_truth_fields() -> None:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )
    result_properties = spec["components"]["schemas"]["LexSearchResultItem"]["properties"]

    assert {
        "trust_tier",
        "grounding_status",
        "canonical_status",
        "reference_resolution_status",
        "structure_quality",
        "constraint_type_canon",
        "route_class",
        "fused_confidence",
        "consistency_score",
        "hallucination_flags_json",
        "quality_band",
        "doc_id",
        "doc_family_id",
        "version_id",
        "jurisdiction",
        "top_domain",
        "effective_from",
        "effective_to",
        "temporal_state",
        "temporal_resolution_status",
        "temporal_source_scope",
        "temporal_source_kind",
        "temporal_confidence",
        "temporal_provenance_json",
        "provision_anchor",
    } <= set(result_properties)


def test_native_settled_draft_is_request_only_and_public_custody_is_locator_only() -> None:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )
    schemas = spec["components"]["schemas"]
    request = schemas["AcquisitionCustodyRecoveryRequest"]
    projection = schemas["AcquisitionCustodyRecoveryProjection"]
    draft = schemas["NativeSettledDraftRecovery"]

    assert "settled_draft" not in request["required"]
    assert request["properties"]["settled_draft"]["anyOf"] == [
        {"$ref": "#/components/schemas/NativeSettledDraftRecovery"},
        {"type": "null"},
    ]
    assert "settled_draft" not in projection["properties"]
    assert set(projection["properties"]) == {"failed_attempt", "head_ref"}
    assert (
        schemas["AcquisitionRouteMutationRequest"]["properties"]["custody_recovery"]["anyOf"][0][
            "$ref"
        ]
        == "#/components/schemas/AcquisitionCustodyRecoveryRequest"
    )
    assert (
        schemas["AcquisitionRouteProjection"]["properties"]["custody_recovery"]["anyOf"][0]["$ref"]
        == "#/components/schemas/AcquisitionCustodyRecoveryProjection"
    )
    assert draft["additionalProperties"] is False
    assert set(draft["required"]) == {"producer_event_id", "ledger_revision", "response_text"}
    assert draft["properties"]["producer_event_id"]["pattern"] == (r"^llm-provider:[a-f0-9]{32}$")
    assert draft["properties"]["ledger_revision"]["type"] == "integer"
    assert draft["properties"]["ledger_revision"]["minimum"] == 1.0
    assert draft["properties"]["response_text"]["minLength"] == 1
    assert draft["properties"]["response_text"]["maxLength"] == 131072


def test_first_acquired_evaluation_is_optional_candidate_only_history_evidence() -> None:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )
    schemas = spec["components"]["schemas"]
    continuation = schemas["RunCandidateSimulationAcquisitionContinuationProjection"]
    history = schemas["RunCandidateSimulationAcquisitionHistoryEntry"]
    evaluation = schemas["RunCandidateSimulationFirstAcquiredEvaluation"]

    assert "first_acquired_evaluation" not in continuation["required"]
    assert continuation["properties"]["first_acquired_evaluation"]["anyOf"] == [
        {"$ref": "#/components/schemas/RunCandidateSimulationFirstAcquiredEvaluation"},
        {"type": "null"},
    ]
    assert history["properties"]["continuation"]["anyOf"][0]["$ref"] == (
        "#/components/schemas/RunCandidateSimulationAcquisitionContinuationProjection"
    )
    assert "continuation" not in history["required"]
    assert evaluation["additionalProperties"] is False
    assert set(evaluation["required"]) == {
        "evaluation_decision_ref",
        "selected_basis_ref",
        "admitted_source_ref",
        "selected_input_ref",
        "selected_result_ref",
    }
    for field, component in {
        "evaluation_decision_ref": "ArtifactRef-Output",
        "selected_basis_ref": "ArtifactRef-Output",
        "admitted_source_ref": "ArtifactRef-Output",
        "selected_input_ref": "ArtifactRef-Output",
        "selected_result_ref": "ArtifactRef-Output",
    }.items():
        assert evaluation["properties"][field]["$ref"] == (f"#/components/schemas/{component}")
    for field, value in {
        "comparison_status": "not_established",
        "comparison_reason_code": "acquisition_prior_frontier_basis_not_established",
        "selected_basis_provenance": "recomputed",
        "authority_purpose": "candidate_observation_only",
        "publication_authority": False,
    }.items():
        assert evaluation["properties"][field]["const"] == value


def test_committed_openapi_has_governed_export_contracts() -> None:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )

    assert "/api/v1/exports/governed-projections" in spec["paths"]
    assert "/api/v1/exports/governed-projections/{projection_id}" in spec["paths"]
    assert "/api/v1/exports/channel-registry" in spec["paths"]


def test_committed_human_decision_contract_keeps_verified_submission_binding() -> None:
    spec = json.loads(
        (REPO_ROOT / "schemas" / "runtime_api_v1.openapi.json").read_text(encoding="utf-8")
    )
    components = spec["components"]["schemas"]
    assert {
        "HumanDecisionPA2ReplaySelector",
        "HumanDecisionProductionReplaySelector",
        "HumanDecisionSubmissionSurface",
    } <= set(components)
    submission_selector = components["HumanDecisionSubmissionSurface"]["properties"]["selector"]
    assert submission_selector["discriminator"]["propertyName"] == "source_kind"
    assert len(submission_selector["oneOf"]) == 2

    for path, method in (
        ("/api/v1/runs/{run_id}/human-decisions", "post"),
        (
            "/api/v1/runs/{run_id}/human-decision-evidence/{artifact_id}/content",
            "get",
        ),
    ):
        headers = {
            parameter["name"]: parameter
            for parameter in spec["paths"][path][method]["parameters"]
            if parameter["in"] == "header"
        }
        assert headers["X-PolicyOS-Human-Decision-Exposure"]["required"] is True

    generated_types = (REPO_ROOT / "packages/runtime-api-client/types.ts").read_text(
        encoding="utf-8"
    )
    generated_client = (
        REPO_ROOT / "packages/runtime-api-client/canonicalRuntimeApiClient.ts"
    ).read_text(encoding="utf-8")
    for name in (
        "HumanDecisionPA2ReplaySelector",
        "HumanDecisionProductionReplaySelector",
        "HumanDecisionSubmissionSurface",
    ):
        assert name in generated_types
    for operation in (
        "getRunHumanDecisionGate",
        "createRunHumanDecision",
        "getRunHumanDecisionEvidenceContent",
    ):
        assert operation in generated_client
