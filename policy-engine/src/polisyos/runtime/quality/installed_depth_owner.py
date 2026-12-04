"""Verify operator-pinned wheel and data identities for installed Depth-N validation."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import sys
import zipfile
from dataclasses import dataclass
from importlib.metadata import distribution
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints

if TYPE_CHECKING:
    from collections.abc import Mapping

_WORKER = "polisyos/runtime/http/services/governed_projection_validation_worker.py"
_OWNER = "tools.quality.validation.check_layer3_gy_depth_n_universality_contract"
_ENTRYPOINTS = {
    "polisyos": "polisyos/__init__.py",
    "polisyos.runtime.quality": "polisyos/runtime/quality/__init__.py",
    "tools": "tools/__init__.py",
    "tools.quality": "tools/quality/__init__.py",
    "tools.quality.validation": "tools/quality/validation/__init__.py",
    __name__: "polisyos/runtime/quality/installed_depth_owner.py",
    _OWNER: "tools/quality/validation/check_layer3_gy_depth_n_universality_contract.py",
    "tools.quality.validation.universality_preflight": (
        "tools/quality/validation/universality_preflight.py"
    ),
    "tools.quality.validation.checkout_guard": "tools/quality/validation/checkout_guard.py",
}
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def _absolute_path(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError("installed owner paths must be absolute")
    return path


_AbsolutePath = Annotated[Path, AfterValidator(_absolute_path)]


class InstalledDepthOwnerError(RuntimeError):
    """A selected installed owner input failed its trust checks."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SignedOwnerManifest(BaseModel):
    """A deployment-selected manifest and its independently pinned public signer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    manifest: _AbsolutePath
    signature: _AbsolutePath
    public_key: _AbsolutePath
    manifest_sha256: _Digest
    public_key_sha256: _Digest

    def read_verified(self) -> dict[str, Any]:
        """Return the exact signed document after checking the configured pins."""
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        raw = self.manifest.read_bytes()
        pem = self.public_key.read_bytes()
        if _sha(raw) != self.manifest_sha256 or _sha(pem) != self.public_key_sha256:
            raise InstalledDepthOwnerError("installed_owner_trust_pin_mismatch")
        try:
            public_key = load_pem_public_key(pem)
            if not isinstance(public_key, Ed25519PublicKey):
                raise InstalledDepthOwnerError("installed_owner_key_not_ed25519")
            public_key.verify(self.signature.read_bytes(), raw)
        except InvalidSignature as exc:
            raise InstalledDepthOwnerError("installed_owner_signature_invalid") from exc
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise InstalledDepthOwnerError("installed_owner_manifest_invalid")
        return payload


class InstalledDepthOwnerInput(BaseModel):
    """Trusted host configuration for the installed Depth-N owner subprocess."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repository_root: _AbsolutePath
    wheel: _AbsolutePath
    release: SignedOwnerManifest
    data: SignedOwnerManifest

    @property
    def identity(self) -> dict[str, str]:
        """Return the immutable manifest subjects expected in the worker's receipt."""
        return {"release": self.release.manifest_sha256, "data": self.data.manifest_sha256}


@dataclass(frozen=True, slots=True)
class VerifiedInstalledDepthOwner:
    """One verified binding between installed code and selected read-only data."""

    owner_file: Path
    repository_root: Path
    artifacts: Mapping[str, str]
    identity: Mapping[str, str]

    def read_history(self, commit: str, name: str) -> str:
        """Read one exact proof-head source selected by the signed data publisher."""
        relative = installed_owner_history_member(commit, name)
        expected = self.artifacts.get(relative)
        if expected is None:
            raise InstalledDepthOwnerError("installed_owner_historical_member_missing")
        raw = _file_under(self.repository_root, relative).read_bytes()
        if f"file:sha256:{_sha(raw)}" != expected:
            raise InstalledDepthOwnerError("installed_owner_historical_member_mismatch")
        return raw.decode()


def installed_owner_history_member(commit: str, name: str) -> str:
    """Address an immutable proof-head input separately from its current source."""
    return f"owner-history/{commit}/{name}"


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _file_under(root: Path, relative: str) -> Path:
    member = PurePosixPath(relative)
    if (
        not member.parts
        or member.is_absolute()
        or ".." in member.parts
        or member.as_posix() != relative
        or "\\" in relative
    ):
        raise InstalledDepthOwnerError("installed_owner_member_path_invalid")
    file = root / member
    if file.resolve(strict=True) != file or not file.is_file():
        raise InstalledDepthOwnerError("installed_owner_member_path_not_regular")
    return file


def _matches(raw: bytes, entry: object) -> bool:
    return (
        isinstance(entry, dict)
        and type(entry.get("bytes")) is int
        and len(raw) == entry["bytes"]
        and _sha(raw) == entry.get("sha256")
    )


def _matches_file(file: Path, entry: object) -> bool:
    if not isinstance(entry, dict) or type(entry.get("bytes")) is not int:
        return False
    with file.open("rb") as source:
        before = os.fstat(source.fileno())
        if before.st_size != entry["bytes"]:
            return False
        actual = hashlib.file_digest(source, "sha256").hexdigest()
        after = os.fstat(source.fileno())
    return (
        before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and actual == entry.get("sha256")
    )


def _installed_package_inventory(root: Path) -> set[str]:
    files = set()
    for package in ("polisyos", "tools"):
        for directory, subdirectories, names in os.walk(root / package):
            current = Path(directory)
            if any((current / name).is_symlink() for name in subdirectories):
                raise InstalledDepthOwnerError("installed_owner_package_symlink")
            for name in names:
                path = (current / name).relative_to(root)
                if "__pycache__" not in path.parts or path.suffix != ".pyc":
                    files.add(path.as_posix())
    return files


def _wheel_owner_file(raw_wheel: bytes, worker_file: Path) -> Path:
    dist = distribution("policy-engine")
    root = Path(dist.locate_file("")).resolve(strict=True)
    prefix = Path(sys.prefix).resolve()
    if (
        prefix == Path(sys.base_prefix).resolve()
        or prefix != Path(sys.exec_prefix).resolve()
        or not root.is_relative_to(prefix)
    ):
        raise InstalledDepthOwnerError("installed_owner_wrong_environment")
    installed_files = dist.files or ()
    recorded = {item.as_posix(): item for item in installed_files}
    if len(recorded) != len(installed_files):
        raise InstalledDepthOwnerError("installed_owner_record_missing_or_ambiguous")
    metadata = [name for name in recorded if name.endswith(".dist-info/METADATA")]
    if len(metadata) != 1:
        raise InstalledDepthOwnerError("installed_owner_record_missing_or_ambiguous")
    if worker_file != _file_under(root, _WORKER):
        raise InstalledDepthOwnerError("installed_owner_worker_origin_mismatch")
    with zipfile.ZipFile(io.BytesIO(raw_wheel)) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise InstalledDepthOwnerError("installed_owner_wheel_members_ambiguous")
        package_files = {
            name
            for name in names
            if name.startswith(("polisyos/", "tools/")) and not name.endswith("/")
        }
        if package_files != _installed_package_inventory(root):
            raise InstalledDepthOwnerError("installed_owner_package_inventory_mismatch")
        wheel_record = PurePosixPath(metadata[0]).with_name("RECORD").as_posix()
        if wheel_record not in names:
            raise InstalledDepthOwnerError("installed_owner_wheel_record_missing_or_ambiguous")
        rows = list(csv.reader(io.StringIO(archive.read(wheel_record).decode("utf-8"))))
        wheel_bindings = {name: (digest, size) for name, digest, size in rows}
        if len(wheel_bindings) != len(rows):
            raise InstalledDepthOwnerError("installed_owner_wheel_record_missing_or_ambiguous")
        for name in sorted(package_files | set(metadata)):
            item = recorded.get(name)
            if item is None or item.hash is None or item.hash.mode != "sha256":
                raise InstalledDepthOwnerError("installed_owner_record_member_missing")
            raw = _file_under(root, name).read_bytes()
            if raw != archive.read(name):
                raise InstalledDepthOwnerError("installed_owner_wheel_member_mismatch")
            digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
            if (
                item.hash.value != digest
                or item.size != len(raw)
                or wheel_bindings.get(name) != (f"sha256={digest}", str(len(raw)))
            ):
                raise InstalledDepthOwnerError("installed_owner_record_member_mismatch")
    for module, name in _ENTRYPOINTS.items():
        spec = find_spec(module)
        if spec is None or spec.origin is None or Path(spec.origin) != _file_under(root, name):
            raise InstalledDepthOwnerError("installed_owner_module_origin_mismatch")
    return _file_under(root, _ENTRYPOINTS[_OWNER])


def verify_installed_depth_owner(
    inputs: InstalledDepthOwnerInput,
    *,
    worker_file: Path,
) -> VerifiedInstalledDepthOwner:
    """Bind actual installed modules and selected data files to signed manifests."""
    try:
        release = inputs.release.read_verified()
        data = inputs.data.read_verified()
        base = data.get("base")
        if (
            inputs.release.public_key_sha256 == inputs.data.public_key_sha256
            or release.get("publisher_key_sha256") != inputs.release.public_key_sha256
            or data.get("authority_effect") != "none"
            or not isinstance(base, dict)
            or base.get("publisher_manifest_sha256") != inputs.release.manifest_sha256
        ):
            raise InstalledDepthOwnerError("installed_owner_data_scope_mismatch")
        wheel = inputs.wheel.read_bytes()
        if not _matches(wheel, release["assets"].get(inputs.wheel.name)):
            raise InstalledDepthOwnerError("installed_owner_release_wheel_mismatch")
        owner_file = _wheel_owner_file(wheel, worker_file)
        root = inputs.repository_root.resolve(strict=True)
        distribution_root = owner_file.parents[3]
        if root.is_relative_to(distribution_root) or distribution_root.is_relative_to(root):
            raise InstalledDepthOwnerError("installed_owner_data_root_overlaps_distribution")
        members = data.get("members")
        if not isinstance(members, dict) or not members:
            raise InstalledDepthOwnerError("installed_owner_data_members_missing")
        artifacts = {}
        for name, member in members.items():
            if not _matches_file(_file_under(root, name), member):
                raise InstalledDepthOwnerError("installed_owner_data_member_mismatch")
            artifacts[name] = f"file:sha256:{member['sha256']}"
        return VerifiedInstalledDepthOwner(
            owner_file,
            root,
            MappingProxyType(artifacts),
            MappingProxyType(inputs.identity),
        )
    except (OSError, ValueError, LookupError, TypeError, zipfile.BadZipFile) as exc:
        raise InstalledDepthOwnerError("installed_owner_material_unavailable") from exc
