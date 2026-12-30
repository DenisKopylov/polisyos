"""The same ordinary deployment has one identity across clean interpreters."""

from __future__ import annotations

import sys
from pathlib import Path

from polisyos.runtime.quality import confidence_ledger as ledger


def test_class_declarations_preserve_the_loaded_manifest_between_interpreters() -> None:
    """A fresh process must not inherit a Pydantic schema's process-local address."""
    import json
    import os
    import subprocess

    if "_polisyos_loaded_host_v1" in vars(sys):
        assert not ledger._ordinary_source_read_active()
        return
    root = Path(__file__).resolve().parents[4]
    script = """
import json
import sys
if sys.argv[1] == "preload":
    from polisyos.common import canonical_profile
from polisyos.runtime.quality import confidence_ledger as ledger

identity = ledger.capture_loaded_deployment_identity()
assert identity.status == "established", ledger._IMPORT_TIME_DEPLOYMENT_IDENTITY_FAILURE
print(json.dumps([identity.deployment_identity, ledger._IMPORT_TIME_AUTHORITY_IMPORT_CLOSURE]))
"""
    observations = []
    for seed, mode in (("1", "direct"), ("17", "preload")):
        completed = subprocess.run(
            [sys.executable, "-B", "-c", script, mode],
            cwd=root,
            env={**os.environ, "PYTHONHASHSEED": seed},
            text=True,
            capture_output=True,
            check=False,
            timeout=180,
        )
        assert completed.returncode == 0, completed.stderr
        identity, closure = json.loads(completed.stdout.strip().splitlines()[-1])
        assert identity and closure
        observations.append((identity, closure))
    assert observations[0] == observations[1]
