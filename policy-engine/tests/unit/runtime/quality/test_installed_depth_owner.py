from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _record_line(name: str, raw: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
    return f"{name},sha256={digest},{len(raw)}\n"


def _sign(tmp_path: Path, name: str, body: dict[str, object]) -> dict[str, str]:
    key = Ed25519PrivateKey.generate()
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    raw = json.dumps(body | {"publisher_key_sha256": _sha(pem)}, sort_keys=True).encode()
    manifest = tmp_path / f"{name}.json"
    signature = tmp_path / f"{name}.sig"
    public_key = tmp_path / f"{name}.pem"
    manifest.write_bytes(raw)
    signature.write_bytes(key.sign(raw))
    public_key.write_bytes(pem)
    return {
        "manifest": str(manifest),
        "signature": str(signature),
        "public_key": str(public_key),
        "manifest_sha256": _sha(raw),
        "public_key_sha256": _sha(pem),
    }


def test_installed_owner_rechecks_signed_wheel_and_data_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from polisyos.runtime.quality import installed_depth_owner as owner

    prefix = tmp_path / "venv"
    root = prefix / "lib" / "site-packages"
    info = root / "policy_engine-1.0.dist-info"
    info.mkdir(parents=True)
    members = dict.fromkeys(
        (*owner._ENTRYPOINTS.values(), owner._WORKER), b"# signed module bytes\n"
    )
    transitive = "polisyos/pdc/_impl/depth_material.py"
    members[transitive] = b"# signed transitive module\n"
    members["policy_engine-1.0.dist-info/METADATA"] = b"Name: policy-engine\nVersion: 1.0\n"
    record_name = "policy_engine-1.0.dist-info/RECORD"

    def recorded_files(contents: dict[str, bytes]) -> bytes:
        return (
            "".join(_record_line(name, raw) for name, raw in contents.items())
            + f"{record_name},,\n"
        ).encode()

    for name, raw in (members | {record_name: recorded_files(members)}).items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    wheel = tmp_path / "policy_engine-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, raw in (members | {record_name: recorded_files(members)}).items():
            archive.writestr(name, raw)

    release = _sign(
        tmp_path,
        "release",
        {
            "assets": {
                wheel.name: {"sha256": _sha(wheel.read_bytes()), "bytes": wheel.stat().st_size}
            }
        },
    )
    artifact_root = tmp_path / "data"
    name = "architecture/policy_design_case/layer3_gy_depth_n_universality_contract.json"
    selected = artifact_root / name
    selected.parent.mkdir(parents=True)
    selected.write_bytes(b"{}")
    data = _sign(
        tmp_path,
        "data",
        {
            "authority_effect": "none",
            "base": {"publisher_manifest_sha256": release["manifest_sha256"]},
            "members": {name: {"sha256": _sha(b"{}"), "bytes": 2}},
        },
    )
    config = owner.InstalledDepthOwnerInput.model_validate(
        {
            "repository_root": str(artifact_root),
            "wheel": str(wheel),
            "release": release,
            "data": data,
        }
    )
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "exec_prefix", str(prefix))
    monkeypatch.setattr(owner, "distribution", lambda _: importlib.metadata.PathDistribution(info))
    monkeypatch.setattr(
        owner,
        "find_spec",
        lambda module: SimpleNamespace(origin=str(root / owner._ENTRYPOINTS[module])),
    )

    def verify() -> owner.VerifiedInstalledDepthOwner:
        return owner.verify_installed_depth_owner(config, worker_file=root / owner._WORKER)

    verified = verify()
    assert verified.repository_root == artifact_root
    assert verified.artifacts == {name: "file:sha256:" + _sha(b"{}")}
    assert verified.identity == config.identity

    from tools.quality.validation import universality_preflight
    from tools.quality.validation.checkout_guard import WrongCheckoutResolvedError

    monkeypatch.setattr(universality_preflight, "_require_grounding_backend", lambda: None)
    with universality_preflight.installed_universality_owner(
        config, worker_file=root / owner._WORKER
    ):
        assert (
            universality_preflight.resolve_universality_owner_root(verified.owner_file)
            == artifact_root
        )
    with pytest.raises(WrongCheckoutResolvedError):
        universality_preflight.resolve_universality_owner_root(verified.owner_file)

    from polisyos.runtime.http.services import governed_projection_validation_worker as worker

    monkeypatch.setattr(worker, "__file__", str(root / owner._WORKER))
    monkeypatch.setattr(
        worker, "_semantic_projection_hash", lambda *args: ("sha256:" + _sha(b"{}"), None)
    )

    def selected_owner(data_root: Path) -> list[str]:
        assert (
            universality_preflight.resolve_universality_owner_root(verified.owner_file) == data_root
        )
        assert (data_root / name).read_bytes() == b"{}"
        assert [child.name for child in data_root.iterdir()] == ["architecture"]
        assert not (data_root / "absent.json").is_file()
        return []

    monkeypatch.setitem(worker._VALIDATORS, "depth-n-cycle-board", selected_owner)
    request = {
        "projection_id": "depth-n-cycle-board",
        "repository_root": str(artifact_root),
        "component_bindings": {name: "sha256:" + _sha(b"{}")},
        "projection_payload": {},
        "installed_depth_owner": config.model_dump(mode="json"),
    }
    receipt = worker._validate_request(request)
    assert receipt["status"] == "passed"
    assert receipt["bound_installed_owner"] == config.identity
    assert receipt["dependency_bindings"][name] == verified.artifacts[name]
    assert receipt["dependency_bindings"]["."].startswith("directory:sha256:")
    assert receipt["dependency_bindings"]["absent.json"] == "missing"

    ambient = artifact_root / ".tmp/ambient.json"
    ambient.parent.mkdir()
    ambient.write_bytes(b"{}")

    def undeclared_owner(data_root: Path) -> list[str]:
        assert {child.name for child in data_root.iterdir()} == {"architecture", ".tmp"}
        return []

    monkeypatch.setitem(worker._VALIDATORS, "depth-n-cycle-board", undeclared_owner)
    receipt = worker._validate_request(request)
    assert receipt["status"] == "failed"
    assert "installed_owner_data_dependency_not_in_manifest" in receipt["issue_codes"]

    selected.write_bytes(b"[]")
    with pytest.raises(
        owner.InstalledDepthOwnerError, match="installed_owner_data_member_mismatch"
    ):
        verify()
    selected.write_bytes(b"{}")
    installed_module = root / transitive
    changed_module = members[transitive].replace(b"signed", b"forged")
    installed_module.write_bytes(changed_module)
    (root / record_name).write_bytes(recorded_files(members | {transitive: changed_module}))
    with pytest.raises(
        owner.InstalledDepthOwnerError, match="installed_owner_wheel_member_mismatch"
    ):
        verify()
