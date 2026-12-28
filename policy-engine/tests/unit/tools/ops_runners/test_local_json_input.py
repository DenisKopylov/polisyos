"""Check bounded predecode for local CLI control and business JSON files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from polisyos.core.artifacts import CoreJsonReadLimits
from tools.ops_runners import _local_json_input as local_json


def _selected_limits(
    *, control_bytes: int = 1024, data_bytes: int = 1024
) -> local_json.LocalJsonInputLimits:
    return local_json.LocalJsonInputLimits(
        control=CoreJsonReadLimits(
            max_bytes=control_bytes,
            max_depth=64,
            max_elements=20_000,
            max_manifest_bytes=control_bytes,
        ),
        data=CoreJsonReadLimits(
            max_bytes=data_bytes,
            max_depth=128,
            max_elements=1_000_000,
            max_manifest_bytes=data_bytes,
        ),
    )


def _profile_payload(*, control_bytes: int, data_bytes: int) -> dict[str, object]:
    return {
        "schema_version": "polisyos.cli_local_json_input_limits.v1",
        "control": {
            "max_bytes": control_bytes,
            "max_depth": 64,
            "max_elements": 20_000,
            "max_manifest_bytes": control_bytes,
        },
        "data": {
            "max_bytes": data_bytes,
            "max_depth": 128,
            "max_elements": 1_000_000,
            "max_manifest_bytes": data_bytes,
        },
    }


def _write_profile(path: Path, *, control_bytes: int, data_bytes: int) -> Path:
    path.write_text(
        json.dumps(_profile_payload(control_bytes=control_bytes, data_bytes=data_bytes)),
        encoding="utf-8",
    )
    return path


def _run_recompute_cli(
    root: Path,
    *,
    profile_path: Path,
    selected_path: Path,
    selector: str = "--request",
    expected_path: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [
        sys.executable,
        "-B",
        "-m",
        "tools.ops_runners.runtime_cli",
        "scientist",
        "recompute-policy-package",
        "--cas-root",
        str(root / "cas"),
        "--local-json-input-limits",
        str(profile_path),
        selector,
        str(selected_path),
    ]
    if expected_path is not None:
        command.extend(("--expected-request", str(expected_path)))
    return subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)


def test_local_json_reader_refuses_oversize_and_does_not_accept_input_owned_limits(
    tmp_path: Path,
) -> None:
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(
            {
                "data": _profile_payload(control_bytes=10_000, data_bytes=10_000),
                "padding": "x" * 200,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(
        local_json.LocalJsonInputRefusalError,
        match="local_json_input_max_bytes_exceeded",
    ):
        local_json.read_local_json_bytes(
            request, kind="data", limits=_selected_limits(data_bytes=128)
        )


def test_local_json_reader_refuses_nonregular_and_overdeep_inputs(tmp_path: Path) -> None:
    with pytest.raises(
        local_json.LocalJsonInputRefusalError,
        match="local_json_input_regular_file_required",
    ):
        local_json.read_local_json_bytes(tmp_path, kind="control", limits=_selected_limits())

    deep = tmp_path / "deep.json"
    deep.write_text("[" * 70 + "0" + "]" * 70, encoding="utf-8")
    shallow_limits = local_json.LocalJsonInputLimits(
        control=CoreJsonReadLimits(1024, 4, 1000, 1024),
        data=CoreJsonReadLimits(1024, 4, 1000, 1024),
    )
    with pytest.raises(
        local_json.LocalJsonInputRefusalError,
        match="local_json_input_structure_bounds_exceeded",
    ):
        local_json.read_local_json_bytes(deep, kind="data", limits=shallow_limits)


def test_local_json_reader_refuses_file_growth_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "growing.json"
    path.write_text('{"value":1}', encoding="utf-8")
    original_fdopen = os.fdopen

    class AppendingStream:
        def __init__(self, stream) -> None:
            self._stream = stream

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback) -> None:
            self._stream.close()

        def fileno(self) -> int:
            return self._stream.fileno()

        def read(self, size: int) -> bytes:
            result = self._stream.read(size)
            with path.open("ab") as target:
                target.write(b" ")
            return result

    monkeypatch.setattr(
        local_json.os,
        "fdopen",
        lambda *args, **kwargs: AppendingStream(original_fdopen(*args, **kwargs)),
    )
    with pytest.raises(
        local_json.LocalJsonInputRefusalError,
        match="local_json_input_changed_during_read",
    ):
        local_json.read_local_json_bytes(path, kind="data", limits=_selected_limits())


def test_local_json_reader_handles_unbounded_operator_integer_without_large_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "small.json"
    path.write_text('{"value":1}', encoding="utf-8")
    huge = 10**50
    limits = _selected_limits(data_bytes=huge)
    original_fdopen = os.fdopen
    requested_sizes: list[int] = []

    class TrackingStream:
        def __init__(self, stream) -> None:
            self._stream = stream

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback) -> None:
            self._stream.close()

        def fileno(self) -> int:
            return self._stream.fileno()

        def read(self, size: int) -> bytes:
            requested_sizes.append(size)
            return self._stream.read(size)

    monkeypatch.setattr(
        local_json.os,
        "fdopen",
        lambda *args, **kwargs: TrackingStream(original_fdopen(*args, **kwargs)),
    )
    assert local_json.read_local_json_bytes(path, kind="data", limits=limits) == b'{"value":1}'
    assert requested_sizes
    assert max(requested_sizes) <= 64 * 1024


def test_cli_rejects_oversize_before_request_parse_and_accepts_raised_data_limit(
    tmp_path: Path,
) -> None:
    profile_path = _write_profile(tmp_path / "limits.json", control_bytes=2048, data_bytes=128)
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps({"padding": "x" * 512}), encoding="utf-8")

    refused = _run_recompute_cli(tmp_path, profile_path=profile_path, selected_path=request_path)
    assert refused.returncode != 0
    assert "local_json_input_max_bytes_exceeded" in refused.stderr

    raised_profile = _write_profile(
        tmp_path / "raised-limits.json", control_bytes=2048, data_bytes=2048
    )
    admitted = _run_recompute_cli(tmp_path, profile_path=raised_profile, selected_path=request_path)
    assert admitted.returncode != 0
    assert "local_json_input_max_bytes_exceeded" not in admitted.stderr
    assert "ValidationError" in admitted.stderr
    assert not list((tmp_path / "cas").rglob("*.json"))


def test_cli_control_refusal_and_broken_profile_precede_readback(tmp_path: Path) -> None:
    profile_path = _write_profile(tmp_path / "limits.json", control_bytes=64, data_bytes=2048)
    ref_path = tmp_path / "ref.json"
    ref_path.write_text(
        json.dumps(
            {
                "artifact_id": "sha256:" + "0" * 64,
                "kind": "runtime.quality.package_recompute",
                "media_type": "application/json",
                "manifest_profile_sha256": "sha256:" + "0" * 64,
            }
        ),
        encoding="utf-8",
    )
    expected_path = tmp_path / "expected.json"
    expected_path.write_text("{}", encoding="utf-8")

    refused = _run_recompute_cli(
        tmp_path,
        profile_path=profile_path,
        selected_path=ref_path,
        selector="--read",
        expected_path=expected_path,
    )
    assert refused.returncode != 0
    assert "local_json_input_max_bytes_exceeded" in refused.stderr

    raised_profile = _write_profile(
        tmp_path / "raised-control-limits.json", control_bytes=2048, data_bytes=2048
    )
    raised = _run_recompute_cli(
        tmp_path,
        profile_path=raised_profile,
        selected_path=ref_path,
        selector="--read",
        expected_path=expected_path,
    )
    assert raised.returncode != 0
    assert "local_json_input_max_bytes_exceeded" not in raised.stderr
    assert "ValidationError" in raised.stderr

    broken_profile = tmp_path / "deep-limits.json"
    broken_profile.write_text("[" * 70 + "0" + "]" * 70, encoding="utf-8")
    broken = _run_recompute_cli(tmp_path, profile_path=broken_profile, selected_path=expected_path)
    assert broken.returncode != 0
    assert "local_json_input_structure_bounds_exceeded" in broken.stderr
