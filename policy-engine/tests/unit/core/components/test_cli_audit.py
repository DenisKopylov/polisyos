"""Local audit CLI diagnostic projection tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from polisyos.core.audit._assembler_errors import IncompleteAuditError
from polisyos.core.components import _cli_audit


def _error_with_missing_artifacts() -> IncompleteAuditError:
    statuses = tuple((f"{index:064x}", "missing_blob", f"{index + 1:064x}") for index in range(12))
    return IncompleteAuditError.for_incomplete_artifacts(statuses)


@pytest.mark.parametrize(
    ("json_mode", "has_statuses"), [(True, True), (False, True), (True, False)]
)
def test_audit_export_local_diagnostic_keeps_full_details_out_of_ordinary_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    json_mode: bool,
    has_statuses: bool,
) -> None:
    error = (
        _error_with_missing_artifacts()
        if has_statuses
        else IncompleteAuditError("Invalid trace encoding")
    )

    class _Assembler:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def export(self, **_kwargs: Any) -> None:
            raise error

    audit_module = SimpleNamespace(
        AuditPackageAssembler=_Assembler,
        ExportOptions=lambda **_kwargs: None,
        ExportProfile=lambda value: value,
        SigningPolicy=lambda value: value,
        IncompleteAuditError=IncompleteAuditError,
    )
    monkeypatch.setattr(
        _cli_audit.importlib,
        "import_module",
        lambda _name: audit_module,
    )
    monkeypatch.setattr(_cli_audit, "build_cli_filesystem_cas", lambda _path: object())
    args = SimpleNamespace(
        cas_root=tmp_path / "cas",
        exclude_kinds="",
        profile="full",
        no_visualization=False,
        signing_policy="warn",
        slsa_mode=None,
        slsa_policy=None,
        runs_dir=tmp_path / "runs",
        run_id="run",
        output=None,
        json=json_mode,
    )

    assert _cli_audit._cmd_audit_export(args) == 1
    output = capsys.readouterr()
    if json_mode:
        payload = json.loads(output.out)
        if not has_statuses:
            assert payload == {"code": "audit_incomplete", "message": "Invalid trace encoding"}
            assert output.err == ""
            return
        assert payload["code"] == "audit_dependency_closure_incomplete"
        assert len(payload["repair_artifact_ids"]) == 12
        assert len(payload["repair_artifacts"]) == 12
        assert len(payload["artifact_statuses"]) == 12
        assert payload["repairable"] == 12
        assert payload["omitted_from_preview"] == 2
        assert output.err == ""
    else:
        assert output.out == ""
        assert "total=12" in output.err
        assert "omitted=2" in output.err
        assert f"{10:064x}" not in output.err
        assert f"{11:064x}" not in output.err
