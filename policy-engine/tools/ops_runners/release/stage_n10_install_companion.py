"""Stage checked-in data for the installed Depth-N Cycle Board verifier."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from polisyos.runtime.quality.installed_depth_owner import (
    InstalledDepthOwnerError,
    SignedOwnerManifest,
    installed_owner_history_member,
)
from tools.quality.validation.depth_n_output_declaration import (
    DEPTH_N_GENERATED_FAMILY,
    DEPTH_N_WORKFLOW,
    read_depth_n_declared_output,
)

_HISTORY_SELECTOR = "tools/quality/validation/check_layer3_gy_second_domain_pack.py"
_REGISTRY = "architecture/generated_artifacts.toml"
_UPSTREAM = "_UPSTREAM_PATHS"
_REISSUE = "WMR_REISSUE_REGISTRY_PATH"
_GIT_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _git(checkout: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(checkout), *args],
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def _member_path(name: str) -> str:
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != name
        or {"..", ".git"}.intersection(path.parts)
        or any(character in name for character in "\\\x00\n\r\t")
    ):
        raise ValueError(f"invalid product-relative member: {name!r}")
    return f"policy-engine/{name}"


def _git_blob(checkout: Path, commit: str, name: str) -> tuple[str, bytes]:
    path = _member_path(name)
    entries = _git(checkout, "ls-tree", "-z", "--full-tree", commit, "--", path)
    record, _, remaining = entries.partition(b"\0")
    identity, _, listed_path = record.partition(b"\t")
    fields = identity.decode().split()
    if (
        remaining
        or listed_path != path.encode()
        or len(fields) != 3
        or fields[:2] != ["100644", "blob"]
        or not _GIT_ID.fullmatch(fields[2])
    ):
        raise ValueError(f"selected member requires a committed regular data blob: {name}")
    oid = fields[2]
    return oid, _git(checkout, "cat-file", "blob", oid)


def _literal_path(node: ast.AST, assignments: dict[str, ast.expr]) -> str:
    value = ast.literal_eval(assignments[node.id] if isinstance(node, ast.Name) else node)
    if not isinstance(value, str):
        raise ValueError("native selector has a non-string input path")
    return value


def _assignments(module: ast.Module) -> dict[str, ast.expr]:
    assignments: dict[str, ast.expr] = {}
    for statement in module.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            name = statement.targets[0]
            if isinstance(name, ast.Name):
                assignments[name.id] = statement.value
    return assignments


def _declared_members(selector: bytes, registry: bytes) -> list[str]:
    module = ast.parse(selector, filename=DEPTH_N_WORKFLOW)
    assignments = _assignments(module)
    output = read_depth_n_declared_output(module)
    reissue = _literal_path(assignments[_REISSUE], assignments)
    upstream = assignments[_UPSTREAM]
    if not isinstance(upstream, ast.Tuple):
        raise ValueError("native upstream selector is not a tuple")
    family = [
        row
        for row in tomllib.loads(registry.decode())["family"]
        if row.get("id") == DEPTH_N_GENERATED_FAMILY
    ]
    if (
        len(family) != 1
        or family[0].get("workflow") != DEPTH_N_WORKFLOW
        or family[0].get("outputs") != [output]
    ):
        raise ValueError("registered Depth-N owner/output differs from pinned native selector")
    declared = {_literal_path(node, assignments) for node in upstream.elts}
    return sorted(declared | {_REGISTRY, output, reissue})


def _release_source(args: argparse.Namespace) -> tuple[str, str, str]:
    release = SignedOwnerManifest(
        manifest=args.release_manifest.resolve(strict=True),
        signature=args.release_signature.resolve(strict=True),
        public_key=args.release_public_key.resolve(strict=True),
        manifest_sha256=args.release_manifest_sha256,
        public_key_sha256=args.release_public_key_sha256,
    ).read_verified()
    data_key = _sha256(args.data_public_key.read_bytes())
    if (
        release.get("schema_version") != "polisyos.local-test-release-manifest.v1"
        or release.get("publisher_key_sha256") != args.release_public_key_sha256
        or data_key != args.data_public_key_sha256
        or data_key == args.release_public_key_sha256
    ):
        raise ValueError("release identity or separate data signer pin mismatch")
    commit = release["source"]["commit"]
    tree = release["source"]["tree"]
    if not all(isinstance(oid, str) and _GIT_ID.fullmatch(oid) for oid in (commit, tree)):
        raise ValueError("release requires a full Git commit and tree identity")
    if (
        _git(args.checkout, "rev-parse", "--verify", f"{commit}^{{commit}}").decode().strip()
        != commit
        or _git(args.checkout, "rev-parse", "--verify", f"{commit}^{{tree}}").decode().strip()
        != tree
    ):
        raise ValueError("pinned Git commit/tree differs from signed release")
    return commit, tree, data_key


def _stage(args: argparse.Namespace) -> dict[str, Any]:
    commit, tree, data_key = _release_source(args)
    selector_oid, selector = _git_blob(args.checkout, commit, DEPTH_N_WORKFLOW)
    history_selector_oid, history_selector = _git_blob(args.checkout, commit, _HISTORY_SELECTOR)
    _, registry = _git_blob(args.checkout, commit, _REGISTRY)
    declared = _declared_members(selector, registry)
    history = _assignments(ast.parse(history_selector, filename=_HISTORY_SELECTOR))
    proof_commit = _literal_path(history["N10A_PROOF_HEAD_COMMIT"], history)
    if not _GIT_ID.fullmatch(proof_commit):
        raise ValueError("native historical selector requires a full Git commit identity")
    _git(args.checkout, "merge-base", "--is-ancestor", proof_commit, commit)
    selected = {name: (commit, name) for name in set(declared) | set(args.member)}
    for name in ("PACK_OUTPUT", "CENSUS_OUTPUT"):
        path = _literal_path(history[name], history)
        relative = installed_owner_history_member(proof_commit, path)
        if relative in selected:
            raise ValueError(f"historical member cannot be overridden: {relative}")
        selected[relative] = (proof_commit, path)
    record: dict[str, Any] = {
        "schema": "polisyos.installed-depth-n-data-manifest.v1",
        "scope": "local_installed_depth_n_freeze_input",
        "authority_effect": "none",
        "base": {
            "commit": commit,
            "tree": tree,
            "publisher_manifest_sha256": args.release_manifest_sha256,
        },
        "data_key_sha256": data_key,
        "selection": {
            "family": DEPTH_N_GENERATED_FAMILY,
            "native_selector": {
                "path": DEPTH_N_WORKFLOW,
                "sha256": _sha256(selector),
                "git_blob": selector_oid,
            },
            "native_history_selector": {
                "path": _HISTORY_SELECTOR,
                "sha256": _sha256(history_selector),
                "git_blob": history_selector_oid,
                "proof_commit": proof_commit,
            },
            "declared_paths": declared,
            "explicit_additions": sorted(set(args.member) - set(declared)),
            "unresolved_by_construction": ["native_runtime_reads_outside_selected_members"],
        },
        "members": {},
    }
    target = args.output.absolute()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".n10-data-") as scratch:
        staged = Path(scratch) / "result"
        staged.mkdir()
        for name, (revision, source_path) in sorted(selected.items()):
            oid, body = _git_blob(args.checkout, revision, source_path)
            member = staged / "data" / name
            member.parent.mkdir(parents=True, exist_ok=True)
            member.write_bytes(body)
            record["members"][name] = {
                "sha256": _sha256(body),
                "bytes": len(body),
                "git_blob": oid,
                "git_commit": revision,
            }
        raw = json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False).encode() + b"\n"
        (staged / "data-manifest.json").write_bytes(raw)
        target.mkdir()
        try:
            staged.replace(target)
        except OSError:
            target.rmdir()
            raise
    return {"manifest_sha256": _sha256(raw), "members": len(selected), "source": record["base"]}


def main() -> int:
    """Materialize selected blobs and emit the exact bytes for detached signing."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True, help="Git repository root")
    parser.add_argument("--output", type=Path, required=True, help="New output directory")
    for role in ("release-manifest", "release-signature", "release-public-key", "data-public-key"):
        parser.add_argument(f"--{role}", type=Path, required=True)
    for role in ("release-manifest", "release-public-key", "data-public-key"):
        parser.add_argument(f"--{role}-sha256", required=True)
    parser.add_argument(
        "--member", action="append", default=[], help="Additional exact product-relative Git blob"
    )
    args = parser.parse_args()
    try:
        summary = _stage(args)
    except (
        InstalledDepthOwnerError,
        KeyError,
        OSError,
        SyntaxError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"Cannot stage Depth-N companion: {exc}\n")
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
