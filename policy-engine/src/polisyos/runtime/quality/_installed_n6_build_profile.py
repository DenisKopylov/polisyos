"""Independently reconcile one selected noneditable distribution for N6 currentness."""

from __future__ import annotations

import base64
import csv
import email.parser
import hashlib
import io
import json
import os
import stat
import sys
import sysconfig
import tomllib
import types
import zipfile
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field

from polisyos.core import artifacts
from polisyos.runtime.quality._n6_source_census import _inspect_n6_source_member_census

if TYPE_CHECKING:
    from types import CodeType, FunctionType

    from polisyos.runtime.quality._n6_source_census import N6SourceCensusGateResult


PROFILE = "noneditable_wheel_loaded_n6_v1"
_SHA256 = r"^sha256:[0-9a-f]{64}$"
_INSTALLER_METADATA = {"INSTALLER", "REQUESTED", "direct_url.json"}
_MODULE_DICT = types.ModuleType.__dict__["__dict__"]


class InstalledN6BuildEvidence(BaseModel):
    """Profile issued outside the wheel and selected by the existing ledger route."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["policyos.runtime.confidence_ledger.build_identity.v2"]
    profile: Literal["noneditable_wheel_loaded_n6_v1"]
    authority_purpose: Literal["n6_technical_build_readiness"]
    issuer_ref: str = Field(min_length=1)
    source_commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    source_tree: str = Field(pattern=r"^[0-9a-f]{40}$")
    runtime_profile_sha256: str = Field(pattern=_SHA256)
    wheel: artifacts.ArtifactRef
    source_inventory: artifacts.ArtifactRef
    project: artifacts.ArtifactRef
    lock: artifacts.ArtifactRef
    source_census: artifacts.ArtifactRef

    def selected_inputs(self) -> tuple[tuple[str, artifacts.ArtifactRef], ...]:
        """Return the complete fixed build-input denominator."""
        return (
            ("wheel", self.wheel),
            ("source_inventory", self.source_inventory),
            ("project", self.project),
            ("lock", self.lock),
            ("source_census", self.source_census),
        )


@dataclass(frozen=True, slots=True)
class _FileIdentity:
    size: int
    sha256: str


class _SourceRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: str
    wheel: str
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["package", "force_include"]


class _GCPSourceRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    source: str
    wheel: str
    archive: str
    bytes: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    kind: Literal["gcp_source"]


class _SourceIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    tree: str = Field(pattern=r"^[0-9a-f]{40}$")


class _ProjectInventory(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    name: Literal["policy-engine"]
    version: str = Field(min_length=1)
    dist_info_root: str
    dist_info_members: list[str]


class _Q2SourceInventory(BaseModel):
    """The portion of the canonical Q2 source inventory consumed by N6."""

    model_config = ConfigDict(extra="ignore", frozen=True, strict=True)

    schema_version: Literal["policyos.e02.q2.complete-wheel-inventory.v3"] = Field(alias="schema")
    source: _SourceIdentity
    rows: list[_SourceRow] = Field(min_length=1)
    rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    package_roots: list[str]
    project_metadata: _ProjectInventory
    gcp_source_rows: list[_GCPSourceRow] = Field(min_length=1)
    gcp_source_rows_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


type _StatKey = tuple[int, int, int, int, int, int]


@dataclass(frozen=True, slots=True)
class InstalledN6Snapshot:
    """Private process observation of a verified installed profile."""

    root: Path
    input_key: tuple[str, ...]
    identity: str
    installed_record_sha256: str
    member_count: int
    source_census_rule: str
    source_census_sha256: str
    source_census_path_count: int
    source_census_path_set_sha256: str
    source_census_limitations: tuple[str, ...]
    members: frozenset[str]
    fence: tuple[tuple[Path, _StatKey], ...]
    binding_objects: tuple[FunctionType, ...]
    binding_codes: tuple[CodeType, ...]

    def remains_bound(
        self, *, root: Path, input_key: tuple[str, ...], bindings: tuple[FunctionType, ...]
    ) -> bool:
        """Check unchanged inputs and loaded callables without recompiling."""
        return (
            self.root == root
            and self.input_key == input_key
            and self.binding_objects == bindings
            and all(
                held is active.__code__
                for held, active in zip(self.binding_codes, bindings, strict=True)
            )
            and all(_stat(path) == held for path, held in self.fence)
        )


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _encode(value: object) -> bytes:
    # This is the canonical JSON byte spelling of the Q2 inventory owner.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _relative(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != name
        or ("\\" in name or ".." in path.parts or "\x00" in name)
    ):
        raise ValueError("n6_build_member_path_invalid")
    return path


def _stat(path: Path) -> _StatKey:
    observed = path.lstat()
    return (
        observed.st_dev,
        observed.st_ino,
        observed.st_mode,
        observed.st_size,
        observed.st_mtime_ns,
        observed.st_ctime_ns,
    )


def _identity(raw: bytes) -> _FileIdentity:
    return _FileIdentity(len(raw), _sha(raw))


def _record(
    raw: bytes, *, self_name: str, external_install_members: frozenset[str] = frozenset()
) -> dict[str, _FileIdentity]:
    rows: dict[str, _FileIdentity] = {}
    seen: set[str] = set()
    for row in csv.reader(io.StringIO(raw.decode("utf-8", "strict")), strict=True):
        if len(row) != 3:
            raise ValueError("n6_build_record_row_invalid")
        name, encoded_hash, size = row
        if name not in external_install_members:
            _relative(name)
        if name in seen:
            raise ValueError("n6_build_record_member_duplicate")
        seen.add(name)
        if name == self_name:
            if encoded_hash or size:
                raise ValueError("n6_build_record_self_row_invalid")
            continue
        if not encoded_hash.startswith("sha256=") or not size.isascii() or not size.isdecimal():
            raise ValueError("n6_build_record_digest_invalid")
        encoded = encoded_hash.removeprefix("sha256=")
        digest = base64.b64decode(encoded + "=", altchars=b"-_", validate=True)
        if len(digest) != 32 or base64.urlsafe_b64encode(digest).decode().rstrip("=") != encoded:
            raise ValueError("n6_build_record_digest_invalid")
        rows[name] = _FileIdentity(int(size), digest.hex())
    if self_name not in seen:
        raise ValueError("n6_build_record_self_row_missing")
    return rows


def _inventory_members(
    raw: bytes,
    evidence: InstalledN6BuildEvidence,
    project_bytes: bytes,
    lock_bytes: bytes,
    source_census: N6SourceCensusGateResult,
) -> tuple[dict[str, _FileIdentity], frozenset[str], str, tuple[tuple[str, str], ...]]:
    inventory = _Q2SourceInventory.model_validate_json(raw)
    project = inventory.project_metadata
    project_source = tomllib.loads(project_bytes.decode("utf-8", "strict")).get("project")
    if (
        inventory.source.commit != evidence.source_commit
        or inventory.source.tree != evidence.source_tree
        or inventory.package_roots != ["polisyos", "tools"]
        or type(project_source) is not dict
        or project_source.get("name") != project.name
        or project_source.get("version") != project.version
        or project.dist_info_root != f"policy_engine-{project.version}.dist-info"
        or inventory.rows_sha256 != _sha(_encode([row.model_dump() for row in inventory.rows]))
        or inventory.gcp_source_rows_sha256
        != _sha(_encode([row.model_dump() for row in inventory.gcp_source_rows]))
    ):
        raise ValueError("n6_build_frozen_inventory_mismatch")
    for name, selected_bytes in (("pyproject.toml", project_bytes), ("uv.lock", lock_bytes)):
        archive_rows = [row for row in inventory.gcp_source_rows if row.source == name]
        if len(archive_rows) != 1:
            raise ValueError("n6_build_frozen_project_and_lock_membership_mismatch")
        row = archive_rows[0]
        if (
            row.wheel != name
            or row.archive != f"policy-engine/{name}"
            or _FileIdentity(row.bytes, row.sha256) != _identity(selected_bytes)
        ):
            raise ValueError("n6_build_frozen_project_and_lock_bytes_mismatch")
    payload = {
        _relative(row.wheel).as_posix(): _FileIdentity(row.bytes, row.sha256)
        for row in inventory.rows
    }
    sources = {_relative(row.source) for row in inventory.rows}
    metadata = frozenset(_relative(path).as_posix() for path in project.dist_info_members)
    owner = _relative(project.dist_info_root)
    if (
        len(owner.parts) != 1
        or len(payload) != len(inventory.rows)
        or len(sources) != len(inventory.rows)
        or len(metadata) != len(project.dist_info_members)
        or set(payload) & metadata
        or {PurePosixPath(name).parts[0] for name in payload} != {"polisyos", "tools"}
        or any(PurePosixPath(name).parts[0] != str(owner) for name in metadata)
        or not {f"{owner}/RECORD", f"{owner}/WHEEL", f"{owner}/METADATA"} <= metadata
    ):
        raise ValueError("n6_build_frozen_inventory_membership_mismatch")
    census_members = _source_census_members(
        source_census, inventory.rows, inventory.gcp_source_rows
    )
    return payload, metadata, str(owner), census_members


def _source_census_members(
    census: N6SourceCensusGateResult,
    rows: list[_SourceRow],
    archive_rows: list[_GCPSourceRow],
) -> tuple[tuple[str, str], ...]:
    census.verify_content_binding()
    # The full Q2 source archive and wheel expose separate membership lists.
    # Keep the diagnostic's original source coordinates for the exact common
    # Python payload, excluding tools and force-included external Python files.
    source = sorted(
        (
            row
            for row in rows
            if row.source.startswith("src/polisyos/") and row.source.endswith(".py")
        ),
        key=lambda row: PurePosixPath(row.source),
    )
    archived = [
        row
        for row in archive_rows
        if row.source.startswith("src/polisyos/") and row.source.endswith(".py")
    ]
    stock_package_paths = {
        row.wheel
        for row in rows
        if row.kind == "package" and row.wheel.startswith("polisyos/") and row.wheel.endswith(".py")
    }
    if (
        any(row.wheel != row.source.removeprefix("src/") for row in source)
        or stock_package_paths - {row.wheel for row in source}
        or any(
            row.wheel != row.source or row.archive != f"policy-engine/{row.source}"
            for row in archived
        )
        or sorted((row.source, row.bytes, row.sha256) for row in source)
        != sorted((row.source, row.bytes, row.sha256) for row in archived)
    ):
        raise ValueError("n6_build_source_wheel_census_membership_mismatch")
    paths = [(row.source, row.sha256) for row in source]
    path_digest = _sha("\n".join(path for path, _ in paths).encode("utf-8"))
    # The v4 path census enumerates filesystem paths. Its content digest
    # orders the same entries by their serialized source coordinates.
    source_bytes_sha256 = _sha(json.dumps(sorted(paths), separators=(",", ":")).encode("utf-8"))
    if (
        not paths
        or not census.source_path_enumeration_complete
        or census.source_path_count != len(paths)
        or census.source_path_set_sha256 != path_digest
        or census.inputs.get("source_bytes_sha256") != source_bytes_sha256
        or "source_read_or_parse_incomplete" in census.unresolved_by_construction
    ):
        raise ValueError("n6_build_direct_census_denominator_mismatch")
    if census.observed_direct_calls:
        raise ValueError("n6_build_direct_census_reports_fixture_call")
    return tuple((row.source, row.wheel) for row in source)


def _recompute_installed_direct_source_census(
    root: Path,
    members: tuple[tuple[str, str], ...],
    reported: N6SourceCensusGateResult,
    *,
    reader: FunctionType,
) -> N6SourceCensusGateResult:
    if reader is not _inspect_n6_source_member_census:
        raise ValueError("n6_build_stock_consumer_binding_mismatch")
    observed = reader(
        tuple((relative, root / installed) for relative, installed in members)
    )
    if observed.observed_direct_calls:
        raise ValueError("n6_build_direct_census_reports_fixture_call")
    if observed != reported:
        raise ValueError("n6_build_installed_direct_census_mismatch")
    return observed


def _wheel_record(
    wheel_bytes: bytes,
    payload: dict[str, _FileIdentity],
    metadata: frozenset[str],
    record: str,
    project_version: str,
) -> dict[str, _FileIdentity]:
    with zipfile.ZipFile(io.BytesIO(wheel_bytes)) as archive:
        members: set[str] = set()
        for info in archive.infolist():
            name = info.filename
            _relative(name.rstrip("/"))
            if stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("n6_build_wheel_member_symlink")
            if info.is_dir():
                continue
            if name in members:
                raise ValueError("n6_build_wheel_member_duplicate")
            members.add(name)
        if members != set(payload) | metadata:
            raise ValueError("n6_build_wheel_membership_mismatch")
        expected = _record(archive.read(record), self_name=record)
        if set(expected) != members - {record} or any(
            expected[name] != row for name, row in payload.items()
        ):
            raise ValueError("n6_build_wheel_record_source_mismatch")
        if any(_identity(archive.read(name)) != row for name, row in expected.items()):
            raise ValueError("n6_build_wheel_record_bytes_mismatch")
        metadata_root = record.removesuffix("RECORD")
        parser = email.parser.BytesParser()
        headers = parser.parsebytes(archive.read(metadata_root + "METADATA"))
        if headers.get("Name") != "policy-engine" or headers.get("Version") != project_version:
            raise ValueError("n6_build_wheel_project_metadata_mismatch")
        wheel_headers = parser.parsebytes(archive.read(metadata_root + "WHEEL"))
        if (
            wheel_headers.get_all("Wheel-Version") != ["1.0"]
            or wheel_headers.get_all("Root-Is-Purelib") != ["true"]
            or wheel_headers.get_all("Tag") != ["py3-none-any"]
        ):
            raise ValueError("n6_build_wheel_profile_mismatch")
        return expected


def _installed_members(
    root: Path, roots: tuple[str, ...]
) -> tuple[dict[str, _FileIdentity], tuple[tuple[Path, _StatKey], ...]]:
    files: dict[str, _FileIdentity] = {}
    fence: list[tuple[Path, _StatKey]] = []

    def walk(path: Path) -> None:
        held = _stat(path)
        fence.append((path, held))
        mode = held[2]
        if stat.S_ISDIR(mode):
            for child in sorted(path.iterdir()):
                walk(child)
        elif stat.S_ISREG(mode):
            files[path.relative_to(root).as_posix()] = _identity(path.read_bytes())
        else:
            raise ValueError("n6_build_installed_member_not_regular")
        if _stat(path) != held:
            raise ValueError("n6_build_installed_members_changed")

    for name in roots:
        tree = root / name
        if not stat.S_ISDIR(tree.lstat().st_mode):
            raise ValueError("n6_build_installed_root_not_directory")
        walk(tree)
    return files, tuple(fence)


def _verify_installed_record(
    root: Path,
    *,
    expected: dict[str, _FileIdentity],
    record_name: str,
    owner: str,
    script_paths: dict[str, Path] | None = None,
) -> tuple[str, tuple[tuple[Path, _StatKey], ...]]:
    scripts = script_paths or {}
    installed, fence = _installed_members(root, ("polisyos", "tools", owner))
    script_fence = []
    for name, path in scripts.items():
        observed = _stat(path)
        if not stat.S_ISREG(observed[2]):
            raise ValueError("n6_build_installed_console_script_not_regular")
        installed[name] = _identity(path.read_bytes())
        script_fence.append((path, observed))
    actual_record = _record(
        (root / record_name).read_bytes(),
        self_name=record_name,
        external_install_members=frozenset(scripts),
    )
    allowed_installer = {f"{owner}/{name}" for name in _INSTALLER_METADATA}
    # Include uv's cache metadata in the inventory only for a RECORD-bound uv install.
    installer_path = f"{owner}/INSTALLER"
    if installed.get(installer_path) == actual_record.get(installer_path) == _identity(b"uv"):
        allowed_installer.add(f"{owner}/uv_cache.json")
    if (
        set(installed) != {*actual_record, record_name}
        or not set(expected) <= actual_record.keys()
        or actual_record.keys() - expected.keys() - allowed_installer - scripts.keys()
        or any(installed[name] != row for name, row in actual_record.items())
        or any(actual_record[name] != row for name, row in expected.items())
    ):
        raise ValueError("n6_build_installed_record_wheel_mismatch")
    return installed[record_name].sha256, (*fence, *script_fence)


def _install_script_paths(root: Path, project_bytes: bytes) -> dict[str, Path]:
    project = tomllib.loads(project_bytes.decode("utf-8", "strict"))["project"]
    names: set[str] = set()
    for field in ("scripts", "gui-scripts"):
        declared = project.get(field, {})
        if type(declared) is not dict:
            raise ValueError("n6_build_console_scripts_invalid")
        names.update(declared)
    if not names:
        return {}
    scripts = Path(sysconfig.get_path("scripts"))
    if (
        root != Path(sysconfig.get_path("purelib")).resolve(strict=True)
        or scripts.resolve(strict=True) != scripts
        or not scripts.is_relative_to(Path(sys.prefix).resolve(strict=True))
        or any(len(_relative(name).parts) != 1 for name in names)
    ):
        raise ValueError("n6_build_installed_console_script_profile_invalid")
    return {os.path.relpath(scripts / name, root): scripts / name for name in names}


def _direct_wheel_fence(
    raw_direct_url: bytes, wheel_bytes: bytes
) -> tuple[tuple[Path, _StatKey], ...]:
    direct_url = json.loads(raw_direct_url)
    if not isinstance(direct_url, dict) or "dir_info" in direct_url:
        raise ValueError("n6_build_install_not_selected_noneditable_wheel")
    archive_info = direct_url.get("archive_info")
    expected_wheel = _identity(wheel_bytes)
    if archive_info in (
        {"hash": f"sha256={expected_wheel.sha256}"},
        {"hashes": {"sha256": expected_wheel.sha256}},
    ):
        return ()
    location = direct_url.get("url")
    if archive_info != {} or not isinstance(location, str):
        raise ValueError("n6_build_install_not_selected_noneditable_wheel")
    # uv omits archive hashes for local wheels. Reconcile the still-retained
    # selected file instead of trusting the unbound installer stamp.
    url = urlsplit(location)
    source = Path(unquote(url.path, errors="strict"))
    if (
        url.scheme != "file"
        or url.netloc not in {"", "localhost"}
        or url.query
        or url.fragment
        or not source.is_absolute()
        or source.suffix != ".whl"
    ):
        raise ValueError("n6_build_install_wheel_location_invalid")
    try:
        held = _stat(source)
        if not stat.S_ISREG(held[2]) or source.resolve(strict=True) != source:
            raise ValueError("n6_build_install_wheel_location_invalid")
        if held[3] != expected_wheel.size:
            raise ValueError("n6_build_install_wheel_bytes_mismatch")
        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected_wheel.sha256 or _stat(source) != held:
            raise ValueError("n6_build_install_wheel_bytes_mismatch")
    except OSError as exc:
        raise OSError("n6_build_install_wheel_unavailable") from exc
    return ((source, held),)


def verify_loaded_origins(root: Path, members: frozenset[str]) -> None:
    """Reject first-party imports outside the exact selected installed member set."""
    for name, module in sys.modules.copy().items():
        if not (
            name == "polisyos"
            or name.startswith("polisyos.")
            or name == "tools"
            or name.startswith("tools.")
        ):
            continue
        if not isinstance(module, types.ModuleType):
            raise ValueError("n6_build_loaded_module_missing")
        # The stock Fabric and Foundry facades are ModuleType subclasses.
        # Read their actual import state without invoking facade attributes.
        namespace = _MODULE_DICT.__get__(module)
        spec = namespace.get("__spec__")
        if (
            spec is None
            or spec.name != namespace.get("__name__")
            or sys.modules.get(spec.name) is not module
        ):
            raise ValueError("n6_build_loaded_origin_spec_mismatch")
        file = namespace.get("__file__")
        expected_stem = spec.name.replace(".", "/")
        if file is None and spec.submodule_search_locations is not None:
            expected_location = str(root / expected_stem)
            if (
                list(spec.submodule_search_locations) != [expected_location]
                or list(namespace.get("__path__", ())) != [expected_location]
                or not any(member.startswith(expected_stem + "/") for member in members)
            ):
                raise ValueError("n6_build_loaded_namespace_outside_install")
            continue
        if (
            not isinstance(file, str)
            or not isinstance(spec.origin, str)
            or not isinstance(spec.loader, SourceFileLoader)
        ):
            raise ValueError("n6_build_loaded_origin_unsupported")
        actual_path = Path(file)
        if not actual_path.is_absolute() or Path(spec.origin) != actual_path:
            raise ValueError("n6_build_loaded_origin_mismatch")
        resolved = actual_path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            raise ValueError("n6_build_loaded_origin_outside_install")
        relative = resolved.relative_to(root).as_posix()
        if relative not in members or relative not in (
            f"{expected_stem}.py",
            f"{expected_stem}/__init__.py",
        ):
            raise ValueError("n6_build_loaded_origin_not_in_selected_member")


def verify_installed_n6_profile(
    *,
    root: Path,
    evidence: InstalledN6BuildEvidence,
    source_census: N6SourceCensusGateResult,
    input_bytes: dict[str, bytes],
    input_key: tuple[str, ...],
    bindings: tuple[FunctionType, ...],
) -> InstalledN6Snapshot:
    """Reconcile selected wheel payload, actual install and direct loaded N6 code."""
    from polisyos.core.components import describe_callable_source

    payload, metadata, owner, source_members = _inventory_members(
        input_bytes["source_inventory"],
        evidence,
        input_bytes["project"],
        input_bytes["lock"],
        source_census,
    )
    if type(tomllib.loads(input_bytes["lock"].decode("utf-8", "strict")).get("version")) is not int:
        raise ValueError("n6_build_project_lock_invalid")
    record_name = f"{owner}/RECORD"
    project_version = owner.removeprefix("policy_engine-").removesuffix(".dist-info")
    expected = _wheel_record(input_bytes["wheel"], payload, metadata, record_name, project_version)
    record_sha256, fence = _verify_installed_record(
        root,
        expected=expected,
        record_name=record_name,
        owner=owner,
        script_paths=_install_script_paths(root, input_bytes["project"]),
    )
    direct_url_path = root / owner / "direct_url.json"
    if direct_url_path.is_file():
        fence += _direct_wheel_fence(direct_url_path.read_bytes(), input_bytes["wheel"])
    if not bindings:
        raise ValueError("n6_build_stock_consumer_binding_mismatch")
    source_census = _recompute_installed_direct_source_census(
        root, source_members, source_census, reader=bindings[-1]
    )
    members = frozenset(expected)
    verify_loaded_origins(root, members)
    observed_bindings = []
    for fn in bindings:
        source = describe_callable_source(fn, expected_module=fn.__module__)
        module = sys.modules[fn.__module__]
        file = module.__file__
        if source.get("basis") != "recomputed" or file is None:
            raise ValueError("n6_build_loaded_callable_not_reconciled")
        relative = Path(file).resolve(strict=True).relative_to(root).as_posix()
        if expected[relative].sha256 != source.get("module_sha256"):
            raise ValueError("n6_build_loaded_callable_not_reconciled")
        observed_bindings.append(source)
    if not bindings or any(_stat(path) != held for path, held in fence):
        raise ValueError("n6_build_install_changed_during_read")
    identity = "policy-engine-deployment:sha256:" + _sha(
        _encode(
            {
                "profile": PROFILE,
                "build_inputs": input_key,
                "runtime_profile_sha256": evidence.runtime_profile_sha256,
                "observed_bindings": observed_bindings,
            }
        )
    )
    return InstalledN6Snapshot(
        root=root,
        input_key=input_key,
        identity=identity,
        installed_record_sha256=record_sha256,
        member_count=len(expected),
        source_census_rule=source_census.census_rule,
        source_census_sha256=source_census.semantic_census_sha256,
        source_census_path_count=source_census.source_path_count,
        source_census_path_set_sha256=source_census.source_path_set_sha256,
        source_census_limitations=source_census.unresolved_by_construction,
        members=members,
        fence=fence,
        binding_objects=bindings,
        binding_codes=tuple(fn.__code__ for fn in bindings),
    )
