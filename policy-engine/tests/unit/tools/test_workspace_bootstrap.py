from __future__ import annotations

import subprocess

from tools.devx.workspace import bootstrap
from tools.devx.workspace._common import PRODUCT_ROOT


def test_bootstrap_doctor_dispatch_runs_the_workspace_module() -> None:
    command = bootstrap._doctor_command(["runtime-oidc", "runtime-signing"])

    assert command[1:3] == ("-m", "tools.devx.workspace.doctor")
    assert command[3:] == (
        "--surface",
        "runtime-oidc",
        "--surface",
        "runtime-signing",
    )

    result = subprocess.run(
        [*command, "--list-surfaces"],
        cwd=PRODUCT_ROOT,
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert "runtime-oidc:" in result.stdout
    assert "runtime-signing:" in result.stdout
