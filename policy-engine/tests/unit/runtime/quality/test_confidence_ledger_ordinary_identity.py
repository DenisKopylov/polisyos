"""The same ordinary deployment has one identity across clean interpreters."""

from __future__ import annotations

import sys
from pathlib import Path

from polisyos.runtime.quality import confidence_ledger as ledger


def test_class_declarations_preserve_the_loaded_manifest_between_interpreters() -> None:
    """Process-local addresses and incidental caches must preserve the source identity."""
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
from pathlib import Path
if sys.argv[1] == "preload":
    from polisyos.common import canonical_profile
    from polisyos.core import contracts
    owned = contracts.ModelInputStepCoverage
from polisyos.runtime.quality import confidence_ledger as ledger

identity = ledger.capture_loaded_deployment_identity()
assert identity.status == "established", ledger._IMPORT_TIME_DEPLOYMENT_IDENTITY_FAILURE
facade = json.loads(ledger._IMPORT_TIME_FACADE_RUNTIME_PROJECTION)
code = json.loads(ledger._IMPORT_TIME_LOADED_CODE_MANIFEST)
name = "polisyos.core.contracts.model_input_step_coverage"
assert (name in code) == (sys.argv[1] == "preload")
if sys.argv[1] == "preload":
    row, = (row for row in facade["bindings"] if row["provider"] == name
            and row["export"] == "ModelInputStepCoverage")
    assert row["implicit_cache_only"] and row["selected"] == "false"
    assert vars(contracts)["ModelInputStepCoverage"] is owned
    root = Path.cwd()
    ledger._assert_loaded_runtime_matches_import_baseline(root)
    for remove in (False, True):
        if remove:
            del contracts.ModelInputStepCoverage
        else:
            contracts.ModelInputStepCoverage = object()
        try:
            ledger._assert_loaded_runtime_matches_import_baseline(root)
        except ledger.ConfidenceLedgerError as exc:
            assert exc.code == "canonical_loaded_runtime_mismatch", exc
        else:
            raise AssertionError("modified cached provider accepted")
        finally:
            contracts.ModelInputStepCoverage = owned
else:
    from polisyos.core import contracts
    owned = contracts.ModelInputStepCoverage
    assert vars(contracts)["ModelInputStepCoverage"] is owned
    ledger._assert_loaded_runtime_matches_import_baseline(Path.cwd())
    assert ledger.capture_loaded_deployment_identity() == identity
    # The provider arrived after capture. Its method code must still match the
    # source even if the facade cache and the provider have the identical object.
    original = owned.require_complete.__code__
    owned.require_complete.__code__ = (lambda self: self).__code__
    try:
        ledger._assert_loaded_runtime_matches_import_baseline(Path.cwd())
    except ledger.ConfidenceLedgerError as exc:
        assert exc.code == "canonical_loaded_runtime_mismatch", exc
    else:
        raise AssertionError("changed late provider code accepted")
    finally:
        owned.require_complete.__code__ = original
source_facade, source_code = ledger._ordinary_deployment_evidence(
    ledger._IMPORT_TIME_AUTHORITY_IMPORT_CLOSURE,
    ledger._IMPORT_TIME_FACADE_RUNTIME_PROJECTION,
    ledger._IMPORT_TIME_LOADED_CODE_MANIFEST,
)
assert json.loads(source_facade)["identity_rule"] == "ordinary_source_routes_v1"
assert name not in json.loads(source_code)
assert ledger.__name__ in json.loads(source_code)
code[ledger.__name__]["source_hash"] = "sha256:" + "0" * 64
_, changed_code = ledger._ordinary_deployment_evidence(
    ledger._IMPORT_TIME_AUTHORITY_IMPORT_CLOSURE,
    ledger._IMPORT_TIME_FACADE_RUNTIME_PROJECTION,
    json.dumps(code),
)
assert changed_code != source_code
prior_identity = ledger._identity(
    "policy-engine-deployment",
    {
        "current_deployment": ledger._IMPORT_TIME_DEPLOYMENT_BASELINE,
        "authority_import_closure": ledger._IMPORT_TIME_AUTHORITY_IMPORT_CLOSURE,
        "facade_runtime_projection": ledger._IMPORT_TIME_FACADE_RUNTIME_PROJECTION,
        "loaded_code_manifest": ledger._IMPORT_TIME_LOADED_CODE_MANIFEST,
    },
)
prior = ledger.observe_n6_deployment_currentness(
    recorded_identity_status="established", recorded_deployment_identity=prior_identity
)
assert prior.status == "stale" and prior.census_verdict == "UNRUN"
assert ledger._OBSERVED_LEDGER_EXECUTION is None
try:
    ledger._require_protected_execution_current()
except ledger.ConfidenceLedgerError as exc:
    assert "controlled_execution_required" in str(exc)
else:
    raise AssertionError("ordinary read authorized a protected operation")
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
            timeout=720,
        )
        assert completed.returncode == 0, completed.stderr
        identity, closure = json.loads(completed.stdout.strip().splitlines()[-1])
        assert identity and closure
        observations.append((identity, closure))
    assert observations[0] == observations[1]
