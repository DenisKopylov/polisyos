"""Non-skipping selected-worker consumers on an explicitly known synthetic DGP."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import pickle
import pydoc
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pytest

from polisyos.core.artifacts.manifest import SchemaInfo
from polisyos.core.artifacts.store import FileSystemCAS, PutOptions
from polisyos.core.canon import CanonSpec, from_canonical_bytes
from polisyos.foundry.methods import causal as public_causal
from polisyos.foundry.methods.catalog import causal as catalog_causal
from polisyos.foundry.methods.catalog.causal import _dowhy_worker as bridge
from polisyos.foundry.methods.catalog.causal.dowhy_identify_estimate import DoWhyIdentifyEstimate
from polisyos.foundry.methods.catalog.causal.protocols import GraphCausalData
from polisyos.foundry.methods.registry import MethodRegistry
from polisyos.ir.analytics.causal import CausalEffectReport, EstimationStatus
from polisyos.scientist.compute.job_spec import JobSpec
from polisyos.scientist.compute.runner import run_job


def dgp(seed: int = 19, n: int = 500) -> GraphCausalData:
    rng = np.random.default_rng(seed)
    x = rng.normal(size=n)
    a = rng.binomial(1, 1 / (1 + np.exp(-x)))
    y = 2 * a + 1.5 * x + rng.normal(size=n)
    return GraphCausalData(
        data=np.column_stack([a, y, x]),
        column_names=["A", "Y", "X"],
        treatment="A",
        outcome="Y",
        covariates=["X"],
        graph_dot="digraph { X -> A; X -> Y; A -> Y; }",
    )


def admit(tmp_path, data):
    store = FileSystemCAS(tmp_path)
    ref = store.put_json(
        data.model_dump(mode="json"),
        PutOptions(
            kind="tests.graph_causal_data",
            media_type="application/json",
            schema=SchemaInfo(name="tests.GraphCausalData", version="2.0.0"),
        ),
        canon_spec=CanonSpec(forbid_floats=False),
    )
    return store, ref


@pytest.fixture
def selected_worker(monkeypatch):
    configured = os.environ.get("E02_TEST_DOWHY_WORKER_PYTHON")
    executable = (
        Path(configured) if configured else bridge._worker_directory() / ".venv" / "bin" / "python"
    )
    assert executable.is_file(), (
        "Install the frozen standalone DoWhy profile before this native test"
    )
    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", str(executable))


def test_missing_installed_profile_assets_are_a_typed_unavailability(tmp_path, monkeypatch):
    missing = tmp_path / "isolated_installation" / "causal" / "_dowhy_worker.py"
    missing.parent.mkdir(parents=True)
    missing.touch()
    monkeypatch.setattr(bridge, "__file__", str(missing))
    with pytest.raises(bridge.WorkerUnavailableError, match="profile assets unavailable"):
        bridge._worker_directory()


def test_worker_capacity_is_preflighted_before_profile_or_subprocess(tmp_path, monkeypatch):
    data = dgp(n=12)
    store, source = admit(tmp_path, data)
    monkeypatch.setattr(
        bridge._worker_process,
        "observe_available_worker_memory",
        lambda: (None, "unknown"),
    )
    monkeypatch.setattr(
        bridge,
        "_worker_directory",
        lambda: pytest.fail("capacity refusal must happen before profile resolution"),
    )

    with (
        bridge.worker_execution_context(store=store, source_ref=source),
        pytest.raises(
            bridge.WorkerUnavailableError, match="working_set capacity is unknown"
        ) as caught,
    ):
        bridge.run_worker(operation="linear_ate", state=data, payload={}, seed=9)

    assert caught.value.capacity_decision.reason == "unknown"
    assert caught.value.capacity_decision.constraints[-1] == ("observed_available_memory", None)


def test_actual_dowhy_adapter_reserves_memory_and_persists_verified_receipt(tmp_path, monkeypatch):
    from polisyos.core.resources import reservation as shared_reservation

    data = dgp(n=12)
    store, source = admit(tmp_path / "cas", data)
    environment_root = tmp_path / "worker-environment"
    executable_bin = environment_root / "bin"
    executable_bin.mkdir(parents=True)
    environment_metadata = environment_root / "pyvenv.cfg"
    environment_metadata.write_text(
        "home = /opt/python312\ninclude-system-site-packages = false\nversion = 3.12.14\n",
        encoding="utf-8",
    )
    executable = environment_root / "worker-python-target"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o700)
    executable_link = executable_bin / "python"
    executable_link.symlink_to(executable)
    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", str(executable_link))
    leases = tmp_path / "leases"
    monkeypatch.setenv("POLISYOS_RESOURCE_RESERVATION_DIR", str(leases))
    payload = {
        "estimand_type": "nonparametric-ate",
        "method_name": "backdoor.linear_regression",
        "control_value": 0,
        "treatment_value": 1,
        "target_units": "ate",
        "confidence_level": 0.95,
        "treatment": data.treatment,
        "outcome": data.outcome,
        "adjustment_set": data.covariates,
    }
    with bridge.worker_execution_context(store=store, source_ref=source):
        request = bridge._bound_request(operation="linear_ate", state=data, payload=payload, seed=9)
        raw = bridge._json_bytes(request)
        _, peak_bytes, _, _ = bridge._resource_estimates(request, len(raw))
        monkeypatch.setattr(
            bridge._worker_process,
            "observe_available_worker_memory",
            lambda: (peak_bytes, "test_dowhy_capacity"),
        )
        monkeypatch.setattr(
            shared_reservation,
            "available_memory_bytes",
            lambda: (peak_bytes, "test_dowhy_capacity"),
        )
        lock = tomllib.loads(
            bridge._worker_process.read_worker_asset(bridge._worker_directory(), "uv.lock").decode()
        )
        versions = {
            package["name"]: package["version"]
            for package in lock["package"]
            if package["name"] not in {"polisyos-dowhy-worker", "colorama", "tzdata"}
        }

        def fake_process(argv, **kwargs):
            request_value = json.loads(kwargs["input_bytes"])
            result = {
                "point": 1.5,
                "interval": None,
                "inference_status": "point_only",
                "standard_error": None,
                "effective_confidence_level": None,
                "identified_estimand": "synthetic fixture estimand",
                "adjustment_set": request_value["parameters"]["adjustment_set"],
                "estimand_type": request_value["parameters"]["estimand_type"],
                "method_name": request_value["parameters"]["method_name"],
                "control_value": request_value["parameters"]["control_value"],
                "treatment_value": request_value["parameters"]["treatment_value"],
                "target_units": request_value["parameters"]["target_units"],
                "estimator_class": (
                    "dowhy.causal_estimators.linear_regression_estimator.LinearRegressionEstimator"
                ),
            }
            response = {
                "schema": "polisyos.dowhy.response.v1",
                "profile": bridge.PROFILE_ID,
                "request_id": request_value["request_id"],
                "request_sha256": request_value["request_sha256"],
                "operation": request_value["operation"],
                "source": request_value["source"],
                "data_sha256": request_value["basis"]["data_sha256"],
                "row_sha256": request_value["basis"]["row_sha256"],
                "graph_sha256": request_value["graph"]["sha256"],
                "python": "3.12.14",
                "versions": versions,
                "authority": "candidate_computation_only",
                "result": result,
            }
            return bridge._worker_process.WorkerProcessResult(
                returncode=0,
                stdout=json.dumps(response, separators=(",", ":")).encode(),
                stderr=b"",
            )

        monkeypatch.setattr(bridge._worker_process, "run_bounded_process", fake_process)
        result = bridge.run_worker(operation="linear_ate", state=data, payload=payload, seed=9)
        original_interpreter = executable.read_bytes()

        def replace_during_invocation(argv, **kwargs):
            response = fake_process(argv, **kwargs)
            executable.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            executable.chmod(0o700)
            return response

        monkeypatch.setattr(
            bridge._worker_process, "run_bounded_process", replace_during_invocation
        )
        with pytest.raises(bridge.WorkerBindingError, match="changed during invocation"):
            bridge.run_worker(operation="linear_ate", state=data, payload=payload, seed=9)
        executable.write_bytes(original_interpreter)
        executable.chmod(0o700)

    receipt = result["parent_observed"]["resource_preflight"]
    assert receipt["admission_scope"] == "cross_process_memory_lease"
    assert receipt["memory_reservation"]["reserved_bytes"] == peak_bytes
    assert receipt["executable_profile"]["profile_id"] == bridge.PROFILE_ID
    assert receipt["executable_profile"]["configured_path"] == str(executable_link)
    assert receipt["executable_profile"]["resolved_path"] == str(executable)
    assert result["parent_observed"]["interpreter"] == str(executable_link)
    executable_identity = result["parent_observed"]["executable_identity"]
    assert executable_identity["configured_path"] == str(executable_link)
    assert (
        executable_identity["executable_sha256"]
        == hashlib.sha256(executable.read_bytes()).hexdigest()
    )
    assert executable_identity["virtual_environment_root"] == str(environment_root)
    assert (
        executable_identity["pyvenv_cfg_sha256"]
        == hashlib.sha256(environment_metadata.read_bytes()).hexdigest()
    )
    assert not list(leases.glob("*.lease"))

    bridge.validate_persisted_worker_response(
        response=result, state=data, store=store, source_ref=source
    )
    alternate_environment = tmp_path / "alternate-worker-environment"
    alternate_bin = alternate_environment / "bin"
    alternate_bin.mkdir(parents=True)
    (alternate_environment / "pyvenv.cfg").write_text(
        "home = /opt/python312\ninclude-system-site-packages = false\nversion = 3.12.14\n",
        encoding="utf-8",
    )
    alternate_executable = alternate_bin / "python"
    alternate_executable.symlink_to(executable)
    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", str(alternate_executable))
    with pytest.raises(bridge.WorkerBindingError, match="executable selection"):
        bridge.validate_persisted_worker_response(
            response=result, state=data, store=store, source_ref=source
        )

    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", str(executable_link))
    changed = copy.deepcopy(result)
    changed["parent_observed"]["interpreter"] = str(tmp_path / "different-python")
    with pytest.raises(bridge.WorkerBindingError, match="executable selection"):
        bridge.validate_persisted_worker_response(
            response=changed, state=data, store=store, source_ref=source
        )

    original_executable = executable.read_bytes()
    executable.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    executable.chmod(0o700)
    with pytest.raises(bridge.WorkerBindingError, match="executable selection"):
        bridge.validate_persisted_worker_response(
            response=result, state=data, store=store, source_ref=source
        )
    executable.write_bytes(original_executable)
    executable.chmod(0o700)

    original_environment_metadata = environment_metadata.read_bytes()
    environment_metadata.write_text(
        "home = /opt/python312\ninclude-system-site-packages = true\nversion = 3.12.14\n",
        encoding="utf-8",
    )
    with pytest.raises(bridge.WorkerBindingError, match="executable selection"):
        bridge.validate_persisted_worker_response(
            response=result, state=data, store=store, source_ref=source
        )
    environment_metadata.write_bytes(original_environment_metadata)

    replacement = tmp_path / "replacement-python"
    replacement.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    replacement.chmod(0o700)
    executable_link.unlink()
    executable_link.symlink_to(replacement)
    with pytest.raises(bridge.WorkerBindingError, match="executable selection"):
        bridge.validate_persisted_worker_response(
            response=result, state=data, store=store, source_ref=source
        )


@pytest.mark.parametrize("mismatch", ["continuous", "treatment", "outcome", "same_column"])
def test_source_contrast_is_checked_before_launch_and_on_replay(tmp_path, monkeypatch, mismatch):
    """The same unsupported contrast must fail before capacity or receipt checks."""
    data = dgp(n=12)
    if mismatch == "continuous":
        data.data[0, 0] = 0.5
    if mismatch == "same_column":
        data = data.model_copy(update={"outcome": data.treatment})
    store, ref = admit(tmp_path, data)
    payload = {"treatment": data.treatment, "outcome": data.outcome}
    if mismatch in {"treatment", "outcome"}:
        payload[mismatch] = "X"
    reason = "both binary treatment arms" if mismatch == "continuous" else "bound treatment/outcome"
    monkeypatch.setattr(
        bridge._worker_process,
        "observe_available_worker_memory",
        lambda: pytest.fail("the incompatible contrast reached capacity admission"),
    )
    with (
        bridge.worker_execution_context(store=store, source_ref=ref),
        pytest.raises(bridge.WorkerBindingError, match=reason),
    ):
        bridge.run_worker(operation="linear_ate", state=data, payload=payload, seed=9)
    response = {
        "operation": "linear_ate",
        "parent_observed": {"request_binding": {"seed": 9, "payload": payload}},
    }
    with pytest.raises(bridge.WorkerBindingError, match=reason):
        bridge.validate_persisted_worker_response(
            response=response, state=data, store=store, source_ref=ref
        )


def test_persisted_worker_consumer_requires_parent_resource_preflight(tmp_path):
    data = dgp(n=12)
    store, source = admit(tmp_path, data)
    response = {
        "operation": "linear_ate",
        "parent_observed": {
            "request_binding": {
                "seed": 9,
                "payload": {
                    "estimand_type": "nonparametric-ate",
                    "method_name": "backdoor.linear_regression",
                    "control_value": 0,
                    "treatment_value": 1,
                    "target_units": "ate",
                    "confidence_level": 0.95,
                    "treatment": data.treatment,
                    "outcome": data.outcome,
                    "adjustment_set": data.covariates,
                },
            }
        },
    }

    with pytest.raises(bridge.WorkerBindingError, match="resource preflight is missing"):
        bridge.validate_persisted_worker_response(
            response=response, state=data, store=store, source_ref=source
        )


def test_every_runtime_required_worker_asset_is_part_of_the_shared_profile_inventory(
    tmp_path, monkeypatch
):
    required = bridge._WORKER_PROFILE_REQUIRED_ASSETS
    assert required == frozenset(
        {"worker.py", "protocol.py", "pyproject.toml", "uv.lock", ".python-version", "README.md"}
    )
    module = tmp_path / "isolated_installation" / "causal" / "_dowhy_worker.py"
    module.parent.mkdir(parents=True)
    module.touch()
    profile = module.parent / "_dowhy_profile"
    profile.mkdir()
    for name in required:
        (profile / name).write_bytes(b"profile asset\n")
    monkeypatch.setattr(bridge, "__file__", str(module))
    assert bridge._worker_directory() == profile

    for missing_name in sorted(required):
        (profile / missing_name).unlink()
        with pytest.raises(bridge.WorkerUnavailableError, match="profile assets unavailable"):
            bridge._worker_directory()
        (profile / missing_name).write_bytes(b"profile asset\n")


def test_public_complete_report_builder_abi_and_real_producer_invocation(
    tmp_path, selected_worker, monkeypatch
):
    assert public_causal.DoWhyIdentifyEstimate is catalog_causal.DoWhyIdentifyEstimate
    assert catalog_causal.DoWhyIdentifyEstimate is DoWhyIdentifyEstimate
    builder = public_causal.DoWhyIdentifyEstimate.report_from_worker_result
    assert pickle.loads(pickle.dumps(builder)) is builder  # noqa: S301 -- same-process trusted ABI bytes
    assert builder.__qualname__ == "DoWhyIdentifyEstimate.report_from_worker_result"
    assert "report_from_worker_result" in pydoc.render_doc(
        public_causal.DoWhyIdentifyEstimate, renderer=pydoc.plaintext
    )
    calls = []

    def observe(**kwargs):
        calls.append(kwargs["response"]["request_sha256"])
        return builder(**kwargs)

    monkeypatch.setattr(
        public_causal.DoWhyIdentifyEstimate, "report_from_worker_result", staticmethod(observe)
    )
    data = dgp()
    store, source = admit(tmp_path, data)
    MethodRegistry.get_instance().register(DoWhyIdentifyEstimate, override=True)
    with bridge.worker_execution_context(store=store, source_ref=source):
        result = run_job(
            JobSpec(job_kind="method", method_fqn=DoWhyIdentifyEstimate.signature.fqn),
            cas_root=tmp_path,
            method_state=data,
        )
    assert not result.issues
    saved = from_canonical_bytes(store.get_bytes(result.method_result_ref))
    report = CausalEffectReport.model_validate(saved["report"])
    assert report.point_estimate == pytest.approx(2.016134929864521)
    assert len(calls) == 1, "The actual producer must execute the supported facade override"
    expected = public_causal.DoWhyIdentifyEstimate.report_from_worker_result(
        data=data, params={}, response=report.metadata["worker"]
    )
    assert len(calls) == 2 and calls[0] == calls[1]
    assert expected == report
    assert CausalEffectReport.model_validate_json(expected.model_dump_json()) == report
    resolved = {p.name: p.default for p in DoWhyIdentifyEstimate.signature.parameters}
    assert builder(data=data, params=resolved, response=report.metadata["worker"]) == report
    assert report.method_params == resolved
    assert bridge.artifacts.ArtifactRef is type(source)


def test_real_worker_job_cas_fresh_python314_reader(tmp_path, selected_worker):
    data = dgp()
    store, source = admit(tmp_path, data)
    MethodRegistry.get_instance().register(DoWhyIdentifyEstimate, override=True)
    spec = JobSpec(
        job_kind="method",
        method_fqn=DoWhyIdentifyEstimate.signature.fqn,
        seed=13,
        input_refs={"dowhy_observational_data": source},
    )
    with bridge.worker_execution_context(store=store, source_ref=source):
        result = run_job(spec, cas_root=tmp_path, method_state=data)
    assert not result.issues
    assert result.method_result_ref is not None
    payload = from_canonical_bytes(store.get_bytes(result.method_result_ref))
    report = payload["report"]
    assert report["status"] == "success", report
    worker = report["metadata"]["worker"]
    assert worker["python"].startswith("3.12.") and worker["versions"]["dowhy"] == "0.14"
    assert worker["source"]["content_sha256"] == hashlib.sha256(store.get_bytes(source)).hexdigest()
    assert payload["envelope"]["confidence_level"] == 0.95
    evidence = from_canonical_bytes(store.get_bytes(result.method_evidence_ref))
    assert evidence["may_not_use_for"] == ["governance_admissibility", "method_validity"]
    assert str(source.artifact_id) in {
        str(ref.artifact_id) for ref in store.get_manifest(result.method_result_ref).inputs
    }
    reader = """
import hashlib,json,sys
from polisyos.core.artifacts.store import FileSystemCAS
from polisyos.core.artifacts.manifest import ArtifactRef
from polisyos.core.canon import from_canonical_bytes
from polisyos.ir.analytics.causal import CausalEffectReport
from polisyos.foundry.methods.catalog.causal.protocols import GraphCausalData
from polisyos.foundry.methods.catalog.causal._dowhy_worker import validate_persisted_worker_response
from polisyos.foundry.methods.causal import DoWhyIdentifyEstimate
store=FileSystemCAS(sys.argv[1])
result_ref=ArtifactRef.model_validate(json.loads(sys.argv[2]))
source=ArtifactRef.model_validate(json.loads(sys.argv[3]))
payload=from_canonical_bytes(store.get_bytes(result_ref))
report=CausalEffectReport.model_validate(payload['report'])
worker=report.metadata['worker']
state=GraphCausalData.model_validate(from_canonical_bytes(store.get_bytes(source)))
validate_persisted_worker_response(response=worker,state=state,store=store,source_ref=source)
assert report==DoWhyIdentifyEstimate.report_from_worker_result(data=state,params={},response=worker)
assert sys.version_info[:2]==(3,14)
assert worker['source']['artifact_ref']==source.model_dump(mode='json')
assert worker['source']['content_sha256']==hashlib.sha256(store.get_bytes(source)).hexdigest()
assert report.confidence_level==.95 and abs(report.point_estimate-2.016134929864521)<1e-10
assert list(report.confidence_interval)==worker['result']['interval']
envelope=report.to_uncertainty_envelope()
assert not envelope.gate_eligible
assert envelope.metadata['gate_eligibility_reason']=='causal_identification_admission_not_established'
assert envelope.confidence_level==.95
assert envelope.confidence_interval==tuple(envelope.numeric_policy.canonicalize(value) for value in worker['result']['interval'])
print(json.dumps({'python':sys.version,'report':report.model_dump(mode='json')},sort_keys=True))
"""
    fresh = subprocess.run(
        [
            sys.executable,
            "-c",
            reader,
            str(tmp_path),
            result.method_result_ref.model_dump_json(),
            source.model_dump_json(),
        ],
        capture_output=True,
        text=True,
        env=os.environ.copy(),
        check=False,
    )
    assert fresh.returncode == 0, fresh.stdout + fresh.stderr
    assert json.loads(fresh.stdout)["report"]["point_estimate"] == pytest.approx(2.016134929864521)
    assert report["confidence_interval"] == pytest.approx([1.8265023190563892, 2.2057675406726527])
    corrupted = json.loads(json.dumps(worker))
    corrupted["parent_observed"]["request_binding"]["payload"]["target_units"] = "att"
    with pytest.raises(bridge.WorkerBindingError, match="binding mismatch"):
        bridge.validate_persisted_worker_response(
            response=corrupted, state=data, store=store, source_ref=source
        )


def test_source_row_permutation_refused_before_worker(tmp_path, selected_worker):
    data = dgp(n=80)
    store, source = admit(tmp_path, data)
    changed = data.model_copy(deep=True)
    changed.data[:, 1] = changed.data[::-1, 1]
    with bridge.worker_execution_context(store=store, source_ref=source):
        report = DoWhyIdentifyEstimate.pure_step(changed, {})["report"]
    assert report.status is EstimationStatus.INPUT_INVALID
    assert report.point_estimate is None and report.confidence_interval is None
    assert "resolved source rows" in report.status_reason


def test_real_persisted_binding_missing_and_malformed_fields_are_typed_refusals(
    tmp_path, selected_worker
):
    data = dgp(n=80)
    store, source = admit(tmp_path, data)
    with bridge.worker_execution_context(store=store, source_ref=source):
        response = DoWhyIdentifyEstimate.pure_step(data, {})["report"].metadata["worker"]
    # Derive the deletion set from the actual non-default producer object.
    required_paths = [(key,) for key in response]
    required_paths += [
        ("parent_observed", key)
        for key in response["parent_observed"]
        if key
        in {
            "worker_lock_sha256",
            "worker_code_sha256",
            "interpreter",
            "executable_identity",
            "request_binding",
            "resource_preflight",
        }
    ]
    required_paths += [
        ("parent_observed", "request_binding", key)
        for key in response["parent_observed"]["request_binding"]
    ]
    required_paths += [("result", key) for key in response["result"]]
    for path in required_paths:
        changed = copy.deepcopy(response)
        parent = changed
        for key in path[:-1]:
            parent = parent[key]
        del parent[path[-1]]
        with pytest.raises(bridge.WorkerBindingError):
            bridge.validate_persisted_worker_response(
                response=changed, state=data, store=store, source_ref=source
            )
    for key in ["versions", "result", "parent_observed"]:
        changed = copy.deepcopy(response)
        changed[key] = []
        with pytest.raises(bridge.WorkerBindingError):
            bridge.validate_persisted_worker_response(
                response=changed, state=data, store=store, source_ref=source
            )
    with bridge.worker_execution_context(store=store, source_ref=source):
        request = bridge._bound_request(
            operation="linear_ate",
            state=data,
            payload=response["parent_observed"]["request_binding"]["payload"],
            seed=0,
        )
    import tomllib

    lock = tomllib.loads((bridge._worker_directory() / "uv.lock").read_text())
    malformed = {key: value for key, value in response.items() if key != "parent_observed"}
    malformed["versions"] = []
    with pytest.raises(bridge.WorkerBindingError):
        bridge._validate_reply(malformed, request, lock)
    # Self-consistent hashes/version markers must not turn malformed JSON scalars
    # into numerical evidence at the persisted consumer boundary.
    for key, values in {
        "point": ["2.0", True, 10**1000],
        "standard_error": ["0.1", False],
        "interval": [["1.0", "3.0"], [True, 3.0], [0, 10**1000]],
        "control_value": [False],
        "treatment_value": [True],
    }.items():
        for value in values:
            changed = copy.deepcopy(response)
            changed["result"][key] = value
            with pytest.raises(bridge.WorkerBindingError):
                bridge.validate_persisted_worker_response(
                    response=changed, state=data, store=store, source_ref=source
                )


@pytest.mark.parametrize(
    "params",
    [
        {"estimand_type": "nonparametric-nie"},
        {"method_name": "backdoor.propensity_score_matching"},
        {"target_units": "att"},
        {"treatment_value": 2},
        {"confidence_level": 0.9},
        {"execution_profile": "shim"},
    ],
)
def test_selected_profile_does_not_relabel_unsupported_requests(params):
    report = DoWhyIdentifyEstimate.pure_step(dgp(n=80), params)["report"]
    assert report.status is EstimationStatus.INPUT_INVALID
    assert report.point_estimate is None and report.confidence_level is None


def test_default_without_actual_source_context_has_no_backend_witness():
    report = DoWhyIdentifyEstimate.pure_step(dgp(n=80), {})["report"]
    assert report.status is EstimationStatus.NUMERICAL_FAILURE
    assert report.metadata["capability"] == "backend_unavailable"
    assert report.point_estimate is None


def instrument_actual_worker(monkeypatch, mutation):
    """Instrument the actual installed backend in a test child; never a fallback."""
    original = subprocess.Popen
    script = str(bridge._worker_directory() / "worker.py")
    matched = []
    prefix = """
import runpy,sys
from dowhy import CausalModel
original=CausalModel.estimate_effect
def controlled(self,*args,**kwargs):
    actual=original(self,*args,**kwargs)
"""
    program = (
        prefix
        + mutation
        + "\n    return actual\nCausalModel.estimate_effect=controlled\nrunpy.run_path(sys.argv[1],run_name='__main__')"
    )

    def launch(args, **kwargs):
        interpreter = os.environ["POLISYOS_DOWHY_WORKER_PYTHON"]
        if args == [interpreter, "-I", script]:
            matched.append(True)
            args = [args[0], "-I", "-c", program, script]
        return original(args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    return matched


def test_actual_worker_interval_instrumentation_matches_the_configured_symlink(
    tmp_path, monkeypatch
):
    profile = tmp_path / "worker-profile"
    profile.mkdir()
    script = profile / "worker.py"
    script.write_text("pass\n", encoding="utf-8")
    monkeypatch.setattr(bridge, "_worker_directory", lambda: profile)

    environment = tmp_path / "worker-environment"
    binary_dir = environment / "bin"
    binary_dir.mkdir(parents=True)
    target = environment / "python312"
    target.write_bytes(b"python interpreter test bytes")
    target.chmod(0o700)
    configured = binary_dir / "python"
    configured.symlink_to(target)
    monkeypatch.setenv("POLISYOS_DOWHY_WORKER_PYTHON", str(configured))

    launches: list[list[str]] = []

    def record_launch(args, **_kwargs):
        launches.append(args)
        return object()

    monkeypatch.setattr(subprocess, "Popen", record_launch)
    mutation = "    actual.get_confidence_intervals=lambda **kwargs:None"
    matched = instrument_actual_worker(monkeypatch, mutation)
    subprocess.Popen([str(configured), "-I", str(script)])

    assert matched == [True]
    assert launches[0][:3] == [str(configured), "-I", "-c"]
    assert mutation in launches[0][3]
    assert launches[0][4] == str(script)

    matched.clear()
    subprocess.Popen([str(target.resolve(strict=True)), "-I", str(script)])
    assert matched == []
    assert launches[1] == [str(target.resolve(strict=True)), "-I", str(script)]


def test_real_estimate_point_only_survives_parent_cas_and_reader(
    tmp_path, selected_worker, monkeypatch
):
    instrumentation = instrument_actual_worker(
        monkeypatch,
        "    actual.get_confidence_intervals=lambda **kwargs:None\n    actual.get_standard_error=lambda:None",
    )
    data = dgp(n=100)
    store, source = admit(tmp_path, data)
    MethodRegistry.get_instance().register(DoWhyIdentifyEstimate, override=True)
    spec = JobSpec(
        job_kind="method",
        method_fqn=DoWhyIdentifyEstimate.signature.fqn,
        input_refs={"dowhy_observational_data": source},
    )
    with bridge.worker_execution_context(store=store, source_ref=source):
        result = run_job(spec, cas_root=tmp_path, method_state=data)
    assert instrumentation, "selected worker was not intercepted for the test mutation"
    assert not result.issues
    reopened = FileSystemCAS(tmp_path)
    persisted = from_canonical_bytes(reopened.get_bytes(result.method_result_ref))
    report = CausalEffectReport.model_validate(persisted["report"])
    assert report.point_estimate is not None
    assert report.status is EstimationStatus.NUMERICAL_FAILURE
    assert report.confidence_interval is None and report.confidence_level is None
    assert not report.to_uncertainty_envelope().gate_eligible
    bridge.validate_persisted_worker_response(
        response=report.metadata["worker"], state=data, store=reopened, source_ref=source
    )


@pytest.mark.parametrize(
    "malformed",
    [
        "[[0.,1.],[2.,3.]]",
        "[0.,1.,2.]",
        "[3.,1.]",
        "[float('nan'),1.]",
        "[0.,float('inf')]",
        "['1.0','3.0']",
        "[True,3.0]",
    ],
)
def test_actual_estimator_malformed_ci_refused_in_parent(
    tmp_path, selected_worker, monkeypatch, malformed
):
    instrumentation = instrument_actual_worker(
        monkeypatch, f"    actual.get_confidence_intervals=lambda **kwargs:{malformed}"
    )
    data = dgp(n=100)
    store, source = admit(tmp_path, data)
    with bridge.worker_execution_context(store=store, source_ref=source):
        report = DoWhyIdentifyEstimate.pure_step(data, {})["report"]
    assert instrumentation, "selected worker was not intercepted for the malformed interval"
    assert report.status is EstimationStatus.NUMERICAL_FAILURE
    assert report.point_estimate is None and report.confidence_interval is None
    assert report.confidence_level is None
