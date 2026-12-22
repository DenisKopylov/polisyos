"""Read one N8 refusal from a fresh controlled verification process."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def test_reopened_n8_refusal_is_unchanged() -> None:
    """Reopen the exact isolated journal and reconcile its N8 refusal."""

    host = sys.__dict__.get("_polisyos_loaded_host_v1")
    assert type(host) is dict
    assert host.get("native_capture_profile") == "locked_wheel_providers"
    selector = host.get("external_source_selector")
    wheel_directory = getattr(selector, "_wheel_directory", None)
    read_limit = getattr(selector, "_read_limit_bytes", None)
    assert isinstance(wheel_directory, Path) and wheel_directory.is_dir()
    assert type(read_limit) is int and read_limit > 0

    from polisyos.core.artifacts import FileSystemCAS
    from polisyos.runtime.quality.confidence_ledger import (
        ConfidenceLedgerSession,
        ConfidenceRiskBudgetScope,
    )

    config_path = Path(os.environ["POLISYOS_N8_RESTART_CONFIG"]).resolve(strict=True)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    scope = ConfidenceRiskBudgetScope.model_validate(config["scope"])
    session = ConfidenceLedgerSession._for_verification(
        Path.cwd(),
        risk_scope=scope,
        artifact_store=FileSystemCAS(Path(config["cas_root"])),
        state_root=Path(config["state_root"]),
    )
    receipt = session.receipt()

    assert receipt.receipt_id == config["receipt_id"]
    checks = [check for check in receipt.checks if check.obligation_class.value == "calibration"]
    assert len(checks) == 1
    assert checks[0].execution_status == "refused"
    assert checks[0].refusal_code == "non_anytime_valid"
    assert checks[0].spend_decimal == "0"
