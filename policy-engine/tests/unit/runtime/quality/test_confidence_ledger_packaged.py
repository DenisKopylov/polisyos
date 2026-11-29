from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
SOURCE_PACKAGE = REPO_ROOT / "src" / "polisyos"
CONFIDENCE_LEDGER = SOURCE_PACKAGE / "runtime" / "quality" / "confidence_ledger.py"

OWNER_IMPORT = """
import importlib
import json
import os
import sys
import types
from pathlib import Path

sys.path.append(os.environ["DEPENDENCY_SITE_PACKAGES"])
import polisyos
base_package = Path(os.environ["BASE_PACKAGE_ROOT"])
if str(base_package) not in polisyos.__path__:
    polisyos.__path__.append(str(base_package))
import polisyos.runtime
base_runtime = base_package / "runtime"
if str(base_runtime) not in polisyos.runtime.__path__:
    polisyos.runtime.__path__.append(str(base_runtime))
quality = types.ModuleType("polisyos.runtime.quality")
quality.__path__ = [
    os.environ["OWNER_QUALITY_DIR"],
    str(base_runtime / "quality"),
]
quality.__package__ = "polisyos.runtime.quality"
sys.modules[quality.__name__] = quality
ledger = importlib.import_module("polisyos.runtime.quality.confidence_ledger")

def package_origins():
    origins = {}
    for name, module in sorted(sys.modules.items()):
        if name == "polisyos" or name.startswith("polisyos."):
            spec = getattr(module, "__spec__", None)
            origin = getattr(spec, "origin", None)
            origins[name] = origin or "<explicit test seam>"
    return origins
"""


def _installed_leaf_overlay(tmp_path: Path) -> tuple[Path, Path]:
    """Install only the confidence-ledger leaf; use source for dependencies."""
    site_packages = tmp_path / "site-packages"
    package_root = site_packages / "polisyos"
    quality_root = package_root / "runtime" / "quality"
    quality_root.mkdir(parents=True)
    for relative in (Path("__init__.py"), Path("runtime") / "__init__.py"):
        target = package_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOURCE_PACKAGE / relative, target)
    shutil.copyfile(CONFIDENCE_LEDGER, quality_root / "confidence_ledger.py")
    return site_packages, quality_root


def _run_owner(
    tmp_path: Path,
    *,
    import_root: Path,
    owner_quality_root: Path,
    body: str,
) -> subprocess.CompletedProcess[str]:
    """Run the explicitly bounded leaf overlay with Python site startup off."""
    cwd = tmp_path / "outside"
    cwd.mkdir(exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(import_root),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "DEPENDENCY_SITE_PACKAGES": sysconfig.get_paths()["purelib"],
        "BASE_PACKAGE_ROOT": str(SOURCE_PACKAGE),
        "OWNER_QUALITY_DIR": str(owner_quality_root),
    }
    return subprocess.run(
        [sys.executable, "-S", "-c", OWNER_IMPORT + body],
        cwd=cwd,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=90,
    )


def _assert_bounded_installed_origins(origins: dict[str, str], *, site_packages: Path) -> None:
    """Prove only the leaf is installed and disclose every repo module origin."""
    overlay_package = (site_packages / "polisyos").resolve()
    owner_name = "polisyos.runtime.quality.confidence_ledger"
    assert owner_name in origins
    for name, origin in origins.items():
        if name == "polisyos.runtime.quality":
            assert origin == "<explicit test seam>"
            continue
        path = Path(origin).resolve()
        if name in {"polisyos", "polisyos.runtime", owner_name}:
            assert path.is_relative_to(overlay_package), (name, origin)
        else:
            assert path.is_relative_to(SOURCE_PACKAGE.resolve()), (name, origin)


def test_installed_leaf_overlay_without_build_identity_is_typed_unrun(
    tmp_path: Path,
) -> None:
    site_packages, quality_root = _installed_leaf_overlay(tmp_path)
    result = _run_owner(
        tmp_path,
        import_root=site_packages,
        owner_quality_root=quality_root,
        body="""
root = ledger._loaded_policy_engine_root()
assert root == Path(os.environ["PYTHONPATH"])
assert not (root / "pyproject.toml").exists()
assert not (root / "uv.lock").exists()
print(json.dumps({
    "identity": ledger.capture_loaded_deployment_identity().model_dump(mode="json"),
    "readiness": ledger.inspect_packaged_deployment_identity().model_dump(mode="json"),
    "origins": package_origins(),
}))
""",
    )
    assert result.returncode == 0, result.stderr
    observation = json.loads(result.stdout)
    _assert_bounded_installed_origins(observation["origins"], site_packages=site_packages)
    assert observation["identity"]["status"] == "not_established"
    assert (
        observation["identity"]["reason_code"] == "packaged_deployment_identity_issuer_unavailable"
    )
    readiness = observation["readiness"]
    assert readiness["verdict"] == "UNRUN"
    assert readiness["inputs"]["package_manifest_present"] is False
    assert readiness["inputs"]["lockfile_present_at_runtime"] is False
    assert readiness["inputs"]["n6_census_verdict"] == "UNRUN"
    assert readiness["unresolved_by_construction"] == [
        "packaged_build_identity_issuer_not_appointed",
        "n6_strangle_census_not_established",
        "deployment_authority_issuer_not_appointed",
    ]


def test_installed_leaf_overlay_refuses_loaded_runtime_authority(
    tmp_path: Path,
) -> None:
    site_packages, quality_root = _installed_leaf_overlay(tmp_path)
    result = _run_owner(
        tmp_path,
        import_root=site_packages,
        owner_quality_root=quality_root,
        body="""
root = ledger._loaded_policy_engine_root()
try:
    ledger._admit_loaded_runtime(root)
except ledger.ConfidenceLedgerError as exc:
    assert exc.code == "packaged_deployment_identity_issuer_unavailable", str(exc)
    print(json.dumps({"authority_admission": "refused", "code": exc.code}))
else:
    raise AssertionError("source-free owner admitted deployment authority")
""",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "authority_admission": "refused",
        "code": "packaged_deployment_identity_issuer_unavailable",
    }


def test_source_checkout_identity_remains_established_control(
    tmp_path: Path,
) -> None:
    source_root = REPO_ROOT / "src"
    quality_root = SOURCE_PACKAGE / "runtime" / "quality"
    result = _run_owner(
        tmp_path,
        import_root=source_root,
        owner_quality_root=quality_root,
        body="""
observation = ledger.capture_loaded_deployment_identity()
assert observation.status == "established", observation.model_dump(mode="json")
assert observation.reason_code is None
assert observation.deployment_identity.startswith("policy-engine-deployment:sha256:")
""",
    )
    assert result.returncode == 0, result.stderr


def test_self_attested_manifest_with_stale_lock_digest_remains_unrun(
    tmp_path: Path,
) -> None:
    site_packages, quality_root = _installed_leaf_overlay(tmp_path)
    (site_packages / "uv.lock").write_text(
        "# package-local lock without an appointed issuer\n", encoding="utf-8"
    )
    (quality_root / "_packaged_deployment_identity.json").write_text(
        json.dumps(
            {
                "schema_version": "candidate.self_attested.v1",
                "lock_sha256": "sha256:" + "0" * 64,
                "n6_census_verdict": "PASS",
            }
        ),
        encoding="utf-8",
    )
    result = _run_owner(
        tmp_path,
        import_root=site_packages,
        owner_quality_root=quality_root,
        body="""
print(json.dumps({
    "identity": ledger.capture_loaded_deployment_identity().model_dump(mode="json"),
    "readiness": ledger.inspect_packaged_deployment_identity().model_dump(mode="json"),
}))
""",
    )
    assert result.returncode == 0, result.stderr
    observation = json.loads(result.stdout)
    assert observation["identity"]["status"] == "not_established"
    assert observation["readiness"]["verdict"] == "UNRUN"
    assert observation["readiness"]["inputs"]["lockfile_present_at_runtime"] is True
    assert observation["readiness"]["inputs"]["package_manifest_present"] is True
    assert observation["readiness"]["inputs"]["n6_census_verdict"] == "UNRUN"


def test_removing_currentness_guard_with_markers_retained_turns_red(
    tmp_path: Path,
) -> None:
    site_packages, quality_root = _installed_leaf_overlay(tmp_path)
    source = CONFIDENCE_LEDGER.read_text(encoding="utf-8")
    guard = "if not _IMPORT_TIME_LOADED_CODE_CONSISTENT:"
    start = source.index("def capture_loaded_deployment_identity(")
    end = source.index("\ndef inspect_packaged_deployment_identity(", start)
    capture = source[start:end]
    assert capture.count(guard) == 1
    mutant = source[:start] + capture.replace(guard, "if False:", 1) + source[end:]
    for marker in (
        "LoadedDeploymentIdentityObservation",
        'status="established"',
        "packaged_deployment_identity_issuer_unavailable",
    ):
        assert marker in mutant
    (quality_root / "confidence_ledger.py").write_text(mutant, encoding="utf-8")
    result = _run_owner(
        tmp_path,
        import_root=site_packages,
        owner_quality_root=quality_root,
        body="""
observation = ledger.capture_loaded_deployment_identity()
assert observation.status == "not_established", observation.model_dump(mode="json")
""",
    )
    assert result.returncode != 0
    assert 'observation.status == "not_established"' in result.stderr
    assert "'status': 'established'" in result.stderr


INSTALLED_N6_CONSUMER = """
import asyncio
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

selection = json.loads(Path(sys.argv[1]).read_bytes())
scratch = Path(sys.argv[2])
mode = sys.argv[3]
purelib = Path(selection["purelib"]).resolve(strict=True)
dependency_site = Path(selection["dependency_site"]).resolve(strict=True)
sys.path.extend([str(purelib), str(dependency_site)])
assert not any((Path(path) / "polisyos").exists() for path in sys.path if path != str(purelib))

from polisyos.core import artifacts
from polisyos.runtime.quality import confidence_ledger as ledger
from polisyos.runtime.quality import generation_cycle as cycle
from polisyos.runtime.quality._installed_n6_build_profile import InstalledN6BuildEvidence, PROFILE
from polisyos.scientist.orchestration.engine.budget import BudgetState

assert ledger._loaded_policy_engine_root() == purelib
assert not (purelib / "pyproject.toml").exists()
assert not (purelib / "uv.lock").exists()
kind = "runtime.quality.confidence_ledger.build_identity"
owner = "cyc05-q2-local-technical-issuer"
registry = purelib / ledger.DEFAULT_REGISTRY_RELATIVE_PATH
trust = scratch / "trusted"
revoked = scratch / "revoked"
identities = scratch / "identities.json"
os.environ.update({
    "POLISYOS_CAS_BACKEND": "filesystem",
    "POLISYOS_CAS_ROOT": str(scratch / "cas"),
    "POLISYOS_SIGN_TRUST_DIR": str(trust),
    "POLISYOS_SIGN_REVOKED_DIR": str(revoked),
    "POLISYOS_SIGN_IDENTITIES": str(identities),
})
store = artifacts.FileSystemCAS(scratch / "cas")

def bound_bytes(locator):
    content = Path(locator["path"]).read_bytes()
    assert len(content) == locator["bytes"]
    assert hashlib.sha256(content).hexdigest() == locator["sha256"]
    return content

def save(name, value):
    (scratch / name).write_text(json.dumps(value, indent=2, sort_keys=True))

def load_run():
    ref = artifacts.ArtifactRef.model_validate_json((scratch / "run-ref.json").read_bytes())
    return artifacts.load_core_json_artifact(store, ref)

def check_consumer(persisted):
    observed = cycle.inspect_generation_cycle_run(persisted)
    assert observed.currentness.status == "current", observed
    assert observed.currentness.census_verdict == "PASS", observed
    assert not any(issue["code"].startswith("strangle_receipt") for issue in observed.issues), observed
    assert cycle.validate_generation_cycle_run_history(persisted) == ()
    return observed

if mode == "produce":
    assert not registry.exists()
    trust.mkdir()
    revoked.mkdir()
    key = artifacts.KeyPair.generate()
    (trust / "issuer.pub").write_bytes(key.public_pem())
    identities.write_text(json.dumps({key.key_id: owner}))
    source = Path(selection["frozen_product"])
    census = cycle.inspect_n6_source_census(source)
    inputs = {
        "wheel": bound_bytes(selection["wheel"]),
        "source_inventory": bound_bytes(selection["source_inventory"]),
        "project": bound_bytes(selection["project_and_lock"]["pyproject.toml"]),
        "lock": bound_bytes(selection["project_and_lock"]["uv.lock"]),
        "source_census": census.model_dump_json().encode(),
    }
    refs = {
        role: store.put_bytes(
            raw, artifacts.PutOptions(kind=f"e02.cp6.cyc05.{role}", media_type="application/octet-stream"),
            return_selected_profile=True,
        ) for role, raw in inputs.items()
    }
    evidence = InstalledN6BuildEvidence(
        schema_version="policyos.runtime.confidence_ledger.build_identity.v2",
        profile=PROFILE,
        authority_purpose="n6_technical_build_readiness",
        issuer_ref=owner,
        source_commit=selection["source"]["commit"],
        source_tree=selection["source"]["tree"],
        runtime_profile_sha256=ledger._content_hash(ledger._python_runtime_manifest()),
        **refs,
    )
    ref = store.put_json(
        evidence.model_dump(mode="json"),
        artifacts.PutOptions(
            kind=kind,
            media_type="application/json",
            schema=artifacts.SchemaInfo(name=kind, version="2"),
            producer=artifacts.ProducerInfo(component=owner, version="e02-cp6-local.v1"),
            inputs=[artifacts.input_ref_from_artifact_ref(ref, role=role) for role, ref in refs.items()],
        ),
        return_selected_profile=True,
    )
    store.sign_artifact(
        ref, artifacts.Ed25519Signer.from_pem(key.private_pem()), signer_identity=owner
    )
    text = (source / ledger.DEFAULT_REGISTRY_RELATIVE_PATH).read_text()
    text += "\\n[[certificate_class_routes]]\\n"
    for field, value in {
        "certificate_class": "n6_build_identity",
        "instrument_id": "constant_unit_e_process",
        "obligation_class": "implementation",
        "certificate_role": "promotion_conformance",
        "claim_polarity": "conformance_only",
        "owner_ref": owner,
        "verifier_kernel_id": "n6_build_identity_reconcile_v1",
        "verifier_ref": "polisyos.runtime.quality.confidence_ledger",
    }.items():
        text += f"{field} = {json.dumps(value)}\\n"
    text += "[certificate_class_routes.build_evidence_ref]\\n"
    for field, value in ref.model_dump(mode="json").items():
        text += f"{field} = {json.dumps(value)}\\n"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(text)
    (scratch / "local-appointment.toml").write_text(text)
    save("build-ref.json", ref.model_dump(mode="json"))
    save("input-refs.json", {role: ref.model_dump(mode="json") for role, ref in refs.items()})
    ready = ledger.inspect_packaged_deployment_identity()
    save("readiness.json", ready.model_dump(mode="json"))
    assert ready.verdict == "PASS", ready

    async def controlled_unavailable_generation(problem, *, cycle_index):
        return SimpleNamespace(status="generation_unavailable", candidates=())

    problem = cycle.DesignProblem.model_validate_json((scratch / "problem.json").read_bytes())
    run = asyncio.run(cycle.GenerationCycleController(
        generation_port=controlled_unavailable_generation,
        repo_root=purelib,
    ).run(problem, budget_state=BudgetState(), max_cycles=1))
    assert run.cycles and run.candidate_summaries, run
    assert all(summary.generation_channel == "grammar_fallback" for summary in run.candidate_summaries)
    assert run.promotion_port.status == "not_promoted", run
    assert run.deployment_identity == ready.inputs["loaded_deployment_identity"], run
    persisted = cycle._historical_generation_cycle_run_projection(run)
    save("generation.json", persisted)
    run_ref = store.put_json(
        persisted, artifacts.PutOptions(kind="e02.cp6.cyc05.generation", media_type="application/json"),
        canon_spec=cycle.CanonSpec(forbid_floats=False, exclude_none=False),
        return_selected_profile=True,
    )
    save("run-ref.json", run_ref.model_dump(mode="json"))
    observed = check_consumer(load_run())
    save("producer-currentness.json", observed.currentness.model_dump(mode="json"))
else:
    assert mode == "read"
    persisted = load_run()
    observed = check_consumer(persisted)
    save("fresh-currentness.json", observed.currentness.model_dump(mode="json"))
    observed_source_opens = []
    track_opens = False

    def audit(event, values):
        if event == "open" and track_opens and isinstance(values[0], str):
            observed_source_opens.append(values[0])

    sys.addaudithook(audit)
    start = time.perf_counter()
    track_opens = True
    again = check_consumer(persisted)
    track_opens = False
    elapsed = time.perf_counter() - start
    assert again.currentness == observed.currentness
    assert not any(
        path.startswith((str(purelib / "polisyos"), str(purelib / "tools"))) and path.endswith(".py")
        for path in observed_source_opens
    ), observed_source_opens
    save("unchanged-io.json", {
        "elapsed_seconds": elapsed,
        "open_events": len(observed_source_opens),
        "installed_python_source_opens": 0,
    })

    failures = {}

    def require_refusal(label):
        current = cycle.inspect_generation_cycle_run(persisted)
        assert current.currentness.status == "not_established", (label, current)
        assert any(
            issue["code"] == "strangle_receipt_currentness_not_established"
            for issue in current.issues
        ), (label, current)
        assert cycle.validate_generation_cycle_run_history(persisted) == (), label
        failures[label] = current.currentness.model_dump(mode="json")

    baseline_route = registry.read_bytes()
    registry.write_bytes(
        baseline_route.split(b"\\n[[certificate_class_routes]]\\ncertificate_class = \\"n6_build_identity\\"", 1)[0]
    )
    try:
        require_refusal("issuer_route_removed")
    finally:
        registry.write_bytes(baseline_route)
    public_key = revoked / "issuer.pub"
    public_key.write_bytes((trust / "issuer.pub").read_bytes())
    try:
        require_refusal("selected_issuer_revoked")
    finally:
        public_key.unlink()

    original_run = cycle.GenerationCycleController.run
    cycle.GenerationCycleController.run = cycle.GenerationCycleController._finish_run_after_loop
    try:
        require_refusal("loaded_canonical_entrypoint_rebound")
    finally:
        cycle.GenerationCycleController.run = original_run

    selected_refs = json.loads((scratch / "input-refs.json").read_bytes())
    for role in ("lock", "source_census"):
        selected_ref = artifacts.ArtifactRef.model_validate(selected_refs[role])
        blob, _ = store._paths(selected_ref.artifact_id)
        saved = blob.read_bytes()
        assert blob.stat().st_nlink == 1
        blob.write_bytes(saved + b"\\nretained drift probe")
        try:
            require_refusal(f"selected_{role}_bytes_changed")
        finally:
            blob.write_bytes(saved)

    check_consumer(persisted)
    unrecorded = purelib / "polisyos" / "_cyc05_probe_unselected.txt"
    try:
        with unrecorded.open("xb") as stream:
            stream.write(b"out of selected package member set")
        require_refusal("loaded_install_changed_after_first_snapshot")
    finally:
        unrecorded.unlink()
    save("refusals.json", failures)
"""


@pytest.mark.skipif(
    not os.environ.get("POLISYOS_E02_CYC05_CP6_INPUTS"),
    reason="requires the selected frozen CP6 installed wheel and its build inputs",
)
def test_selected_cp6_wheel_produces_and_reopens_current_n6(tmp_path: Path) -> None:
    """Sign, produce, and read one technical N6 witness in the actual CP6 prefix."""
    from tests._helpers.controlled_candidate_profile import _problem

    binding = Path(os.environ["POLISYOS_E02_CYC05_CP6_INPUTS"]).resolve(strict=True)
    selected = json.loads(binding.read_bytes())
    python = Path(selected["python"])
    cwd = Path(selected["neutral_cwd"])
    purelib = Path(selected["purelib"])
    local_route = purelib / "architecture/production_quality/confidence_ledger.toml"
    assert not local_route.exists()
    (tmp_path / "problem.json").write_text(_problem("installed_n6_currentness").model_dump_json())
    environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    try:
        for mode in ("produce", "read"):
            result = subprocess.run(
                [
                    str(python),
                    "-I",
                    "-S",
                    "-B",
                    "-c",
                    INSTALLED_N6_CONSUMER,
                    str(binding),
                    str(tmp_path),
                    mode,
                ],
                cwd=cwd,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=240,
            )
            (tmp_path / f"{mode}.stdout").write_text(result.stdout)
            (tmp_path / f"{mode}.stderr").write_text(result.stderr)
            assert result.returncode == 0, result.stderr
        assert (tmp_path / "producer-currentness.json").read_bytes() == (
            tmp_path / "fresh-currentness.json"
        ).read_bytes()
    finally:
        local_route.unlink(missing_ok=True)
