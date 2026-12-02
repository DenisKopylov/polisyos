"""Exercise the installed Runtime CLI's read-only commands."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tools.ops_runners import runtime_cli

_PACKET = "sha256:" + "1" * 64
_PROFILE = "sha256:" + "2" * 64
_CAVEAT = "Non-rejection cannot establish untreated potential-outcome parallel trends."


def _candidate_packet_args() -> list[str]:
    return [
        "artifact",
        "causal-preview",
        _PACKET,
        "--manifest-profile-sha256",
        _PROFILE,
        "--runtime-url",
        "https://runtime.example.test",
    ]


def _candidate_packet(point: float) -> dict:
    return {
        "meta": {"request_id": "selected-candidate"},
        "artifact": {
            "artifact_id": _PACKET,
            "manifest_profile_sha256": _PROFILE,
            "kind": "scientist.decision_packet",
            "media_type": "application/json",
            "mode": "json",
            "canon_read_status": "declared_bytes_conformant",
            "size_bytes": 479,
            "max_bytes": 65536,
            "preview": None,
            "decision_packet_preview": {
                "causal_projection_status": "reconciled",
                "causal": {
                    "report_ref": "sha256:" + "3" * 64,
                    "report_manifest_profile_sha256": "sha256:" + "4" * 64,
                    "method_result_ref": {
                        "artifact_id": "sha256:" + "5" * 64,
                        "manifest_profile_sha256": "sha256:" + "6" * 64,
                        "kind": "scientist.method_result.causal.inference.did",
                        "media_type": "application/json",
                    },
                    "observational_source_ref": {
                        "artifact_id": "sha256:" + "7" * 64,
                        "manifest_profile_sha256": "sha256:" + "8" * 64,
                        "kind": "scientist.observational_data",
                        "media_type": "application/json",
                    },
                    "method": "difference_in_differences",
                    "status": "success",
                    "point_estimate": point,
                    "diagnostics": [
                        {"details": {"identification_authority": False, "limitation": _CAVEAT}}
                    ],
                },
            },
        },
    }


@pytest.mark.parametrize("point", [3.0, 7.0])
def test_candidate_causal_preview_reads_only_the_exact_runtime_packet(
    point: float, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _candidate_packet(point)
    seen = []

    def get(url, **kwargs):
        seen.append((url, kwargs))
        return httpx.Response(200, json=payload)

    monkeypatch.setattr(httpx, "get", get)

    assert runtime_cli.main(_candidate_packet_args()) == 0

    assert len(seen) == 1
    url, request = seen[0]
    assert url == f"https://runtime.example.test/api/v1/artifacts/{_PACKET}/content"
    assert request["params"] == {
        "manifest_profile_sha256": _PROFILE,
        "candidate_causal_preview": "true",
    }
    assert request["follow_redirects"] is False
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "artifact_id": _PACKET,
        "manifest_profile_sha256": _PROFILE,
        "authority_scope": "candidate_only",
        "causal_projection_status": "reconciled",
        "causal": payload["artifact"]["decision_packet_preview"]["causal"],
    }


@pytest.mark.parametrize(
    "mutation",
    [
        "foreign_profile",
        "legacy_default",
        "raw_preview",
        "authority",
        "numeric_zero",
        "missing_source",
    ],
)
def test_candidate_causal_preview_refuses_a_different_response_shape(
    mutation: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = _candidate_packet(7.0)
    artifact = payload["artifact"]
    causal = artifact["decision_packet_preview"]["causal"]
    if mutation == "foreign_profile":
        artifact["manifest_profile_sha256"] = "sha256:" + "9" * 64
    elif mutation == "legacy_default":
        artifact["decision_packet_preview"]["causal_projection_status"] = "legacy_default"
    elif mutation == "raw_preview":
        artifact["preview"] = {"causal": causal}
    elif mutation in {"authority", "numeric_zero"}:
        causal["diagnostics"][0]["details"]["identification_authority"] = {
            "authority": True,
            "numeric_zero": 0,
        }[mutation]
    else:
        causal["observational_source_ref"].pop("manifest_profile_sha256")
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json=payload))

    assert runtime_cli.main(_candidate_packet_args()) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "did not return the selected" in output.err


def test_candidate_causal_preview_retains_runtime_unavailability(monkeypatch, capsys) -> None:
    payload = _candidate_packet(7.0)
    payload["artifact"]["decision_packet_preview"] = {
        "causal_projection_status": "not_established",
        "causal": None,
    }
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(200, json=payload))

    assert runtime_cli.main(_candidate_packet_args()) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["causal_projection_status"] == "not_established"
    assert output["causal"] is None


def test_candidate_causal_preview_preserves_http_refusal(monkeypatch, capsys) -> None:
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: httpx.Response(409))

    assert runtime_cli.main(_candidate_packet_args()) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "HTTP 409" in output.err


def test_candidate_causal_preview_requires_profile_before_transport(monkeypatch) -> None:
    monkeypatch.setattr(httpx, "get", lambda *a, **kw: pytest.fail("unexpected request"))

    with pytest.raises(SystemExit) as error:
        runtime_cli.main(["artifact", "causal-preview", _PACKET, "--runtime-url", "http://local"])
    assert error.value.code == 2


def test_replay_profile_preflight_dispatch_sets_assigned_environment(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from polisyos.runtime.quality import n5_replay_execution as replay
    from tests.unit.runtime.quality.test_n5_replay_execution import _spec

    action = replay.N5ReplayNativePreflightAction(launch_spec=_spec(), cas_root=str(tmp_path))
    action_path = tmp_path / "action.json"
    action_path.write_text(action.model_dump_json(), encoding="utf-8")
    seen = []

    def observe(value):
        seen.append(
            (value, os.environ.get("POLISYOS_STRICT"), os.environ.get("FOUNDRY_SHAPE_CHECK"))
        )
        return SimpleNamespace(model_dump_json=lambda: json.dumps({"observed": True}))

    monkeypatch.setattr(replay, "observe_n5_replay_native_preflight", observe)
    assert (
        runtime_cli.main(["scientist", "n5-replay-profile-preflight", "--action", str(action_path)])
        == 0
    )
    assert seen == [(action, "1", "0")]
    assert replay._worker_result_payload(capsys.readouterr().out) == '{"observed": true}'
