"""Validate release version, immutable source, and fragment snapshot identity."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

_TAG_PATTERN = re.compile(r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_OBJECT_ID_PATTERN = re.compile(r"^[0-9a-f]{40,64}$")
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FRAGMENT_DOMAIN = b"policyos-release-fragment-snapshot-v1\0"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate PolicyOS release source and version")
    parser.add_argument("--tag", help="Git tag in vMAJOR.MINOR.PATCH form")
    parser.add_argument("--pyproject", default="policy-engine/pyproject.toml")
    parser.add_argument(
        "--package-json", default="policy-engine/apps/runtime-dashboard/package.json"
    )
    parser.add_argument(
        "--release-fragments-root", default="policy-engine/_build/release-fragments"
    )
    parser.add_argument("--source-root", default=".", help="Git checkout to verify")
    parser.add_argument("--event-sha", help="GitHub event's immutable commit SHA")
    parser.add_argument("--expected-source-commit")
    parser.add_argument("--expected-source-tree")
    parser.add_argument("--expected-fragment-count", type=int)
    parser.add_argument("--expected-fragment-sha256")
    parser.add_argument("--release-notes-file")
    parser.add_argument("--expected-notes-sha256")
    parser.add_argument("--source-only", action="store_true", help="Verify and emit source pins")
    parser.add_argument("--verify-remote-tag", action="store_true")
    parser.add_argument("--repository", help="GitHub owner/repository for remote tag check")
    parser.add_argument("--github-output", help="Optional GitHub output file path")
    return parser.parse_args()


def _validate_tag(tag: str) -> str:
    match = _TAG_PATTERN.fullmatch(tag)
    if match is None:
        raise SystemExit("Release tag must be in vMAJOR.MINOR.PATCH form")
    return ".".join(match.groups())


def _git(source_root: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(source_root), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", errors="replace")
        raise SystemExit(f"Cannot resolve release source with Git: {str(detail).strip() or exc}") from exc
    return result.stdout.strip()


def _validate_object_id(value: str, label: str) -> str:
    normalized = value.lower()
    if _OBJECT_ID_PATTERN.fullmatch(normalized) is None:
        raise SystemExit(f"Invalid {label} Git object id")
    return normalized


def _source_identity(source_root: Path) -> tuple[str, str]:
    root = source_root.resolve()
    if not root.is_dir():
        raise SystemExit(f"Source checkout does not exist: {root}")
    commit = _validate_object_id(_git(root, "rev-parse", "--verify", "HEAD^{commit}"), "HEAD")
    tree = _validate_object_id(_git(root, "rev-parse", "--verify", "HEAD^{tree}"), "HEAD tree")
    dirty = _git(root, "status", "--porcelain=v1", "--untracked-files=no")
    if dirty:
        raise SystemExit("Release source checkout has tracked changes; refusing to bind source")
    return commit, tree


def _tag_identity(source_root: Path, tag: str) -> tuple[str, str]:
    _validate_tag(tag)
    ref = f"refs/tags/{tag}"
    commit = _validate_object_id(
        _git(source_root, "rev-parse", "--verify", f"{ref}^{{commit}}"),
        "tag commit",
    )
    tree = _validate_object_id(
        _git(source_root, "rev-parse", "--verify", f"{ref}^{{tree}}"),
        "tag tree",
    )
    return commit, tree


def verify_source_checkout(
    source_root: Path,
    *,
    tag: str | None = None,
    event_sha: str | None = None,
    expected_commit: str | None = None,
    expected_tree: str | None = None,
) -> tuple[str, str]:
    """Verify checkout identity and optional trigger/tag bindings."""
    if bool(expected_commit) != bool(expected_tree):
        raise SystemExit("Expected source commit and tree must be supplied together")

    current_commit, current_tree = _source_identity(source_root)
    if tag is not None:
        tag_commit, tag_tree = _tag_identity(source_root, tag)
        if (current_commit, current_tree) != (tag_commit, tag_tree):
            raise SystemExit(
                f"Selected tag {tag} does not resolve to the checked-out commit/tree"
            )
        if event_sha is not None and _validate_object_id(event_sha, "event SHA") != tag_commit:
            raise SystemExit(f"Selected tag {tag} does not match the workflow event commit")

    if event_sha is not None:
        normalized_event_sha = _validate_object_id(event_sha, "event SHA")
        if current_commit != normalized_event_sha:
            raise SystemExit("Checked-out commit does not match the workflow event commit")

    if expected_commit is not None and expected_tree is not None:
        expected = (
            _validate_object_id(expected_commit, "expected source commit"),
            _validate_object_id(expected_tree, "expected source tree"),
        )
        if (current_commit, current_tree) != expected:
            raise SystemExit("Checked-out commit/tree does not match the prepared release source")

    return current_commit, current_tree


def release_fragment_identity(fragments_dir: Path) -> tuple[int, str]:
    """Return a deterministic identity for a complete TOML fragment directory."""
    if fragments_dir.is_symlink() or not fragments_dir.is_dir():
        raise SystemExit(f"Release fragment snapshot is not a directory: {fragments_dir}")
    entries = sorted(fragments_dir.iterdir(), key=lambda path: path.name)
    if not entries:
        raise SystemExit(f"No release fragments found in {fragments_dir}")

    digest = hashlib.sha256(_FRAGMENT_DOMAIN)
    count = 0
    for path in entries:
        if path.is_symlink() or not path.is_file() or path.suffix != ".toml":
            raise SystemExit(
                f"Unexpected non-TOML or linked entry in release snapshot: {path.name}"
            )
        name = path.name.encode("utf-8")
        content = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
        count += 1
    return count, digest.hexdigest()


def release_notes_sha256(notes_file: Path) -> str:
    """Hash a regular rendered-notes file without following symlinks."""
    if notes_file.is_symlink() or not notes_file.is_file():
        raise SystemExit(f"Release notes file is missing or not regular: {notes_file}")
    return hashlib.sha256(notes_file.read_bytes()).hexdigest()


def resolve_release_fragments_dir(version: str, release_root: Path) -> Path:
    fragments_dir = release_root / version
    if fragments_dir.is_symlink() or not fragments_dir.is_dir():
        raise SystemExit(
            f"Release fragment snapshot is missing for {version}: {fragments_dir}. "
            "Stage a versioned snapshot and transfer it before running release consumers."
        )
    return fragments_dir


def _write_github_output(path: str, values: dict[str, str | int]) -> None:
    output_path = Path(path)
    with output_path.open("a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")


def verify_remote_tag(
    *,
    tag: str,
    repository: str,
    expected_commit: str,
    expected_tree: str,
) -> None:
    """Resolve the GitHub tag ref and prove it still targets the prepared source."""
    _validate_tag(tag)
    if _REPOSITORY_PATTERN.fullmatch(repository) is None:
        raise SystemExit("Repository must be an owner/name pair")
    expected = (
        _validate_object_id(expected_commit, "expected source commit"),
        _validate_object_id(expected_tree, "expected source tree"),
    )

    def api_json(endpoint: str) -> dict[str, Any]:
        try:
            result = subprocess.run(
                ["gh", "api", endpoint],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
                env=os.environ.copy(),
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = getattr(exc, "stderr", "")
            if isinstance(detail, bytes):
                detail = detail.decode("utf-8", errors="replace")
            raise SystemExit(
                f"Cannot recheck remote release tag from GitHub API: {str(detail).strip() or exc}"
            ) from exc
        try:
            payload = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"GitHub API returned invalid JSON for {endpoint}") from exc
        if not isinstance(payload, dict):
            raise SystemExit(f"GitHub API returned an invalid object for {endpoint}")
        return payload

    ref = api_json(f"repos/{repository}/git/ref/tags/{tag}")
    target = ref.get("object")
    visited: set[str] = set()
    for _ in range(16):
        if not isinstance(target, dict):
            raise SystemExit("GitHub tag ref has no typed target object")
        object_type = target.get("type")
        object_sha = target.get("sha")
        if not isinstance(object_sha, str):
            raise SystemExit("GitHub tag ref target has no object id")
        object_sha = _validate_object_id(object_sha, "remote tag target")
        if object_sha in visited:
            raise SystemExit("GitHub tag object chain contains a cycle")
        visited.add(object_sha)
        if object_type == "commit":
            commit = object_sha
            break
        if object_type != "tag":
            raise SystemExit(f"GitHub release tag resolves to unsupported object type: {object_type}")
        annotated = api_json(f"repos/{repository}/git/tags/{object_sha}")
        target = annotated.get("object")
    else:
        raise SystemExit("GitHub release tag has too many annotated tag layers")

    commit_payload = api_json(f"repos/{repository}/git/commits/{commit}")
    tree_payload = commit_payload.get("tree")
    if not isinstance(tree_payload, dict) or not isinstance(tree_payload.get("sha"), str):
        raise SystemExit("GitHub commit response has no tree object id")
    tree = _validate_object_id(tree_payload["sha"], "remote tag tree")
    if (commit, tree) != expected:
        raise SystemExit("Remote release tag no longer resolves to the prepared commit/tree")


def main() -> int:
    args = parse_args()

    if args.verify_remote_tag:
        if not all((args.tag, args.repository, args.expected_source_commit, args.expected_source_tree)):
            raise SystemExit(
                "Remote tag verification requires tag, repository, expected source commit, and tree"
            )
        verify_remote_tag(
            tag=args.tag,
            repository=args.repository,
            expected_commit=args.expected_source_commit,
            expected_tree=args.expected_source_tree,
        )
        print(f"Remote release tag {args.tag} still selects the prepared commit/tree.")
        return 0

    if args.release_notes_file is not None:
        notes_digest = release_notes_sha256(Path(args.release_notes_file))
        if args.expected_notes_sha256 is not None:
            expected_digest = args.expected_notes_sha256.lower()
            if _SHA256_PATTERN.fullmatch(expected_digest) is None:
                raise SystemExit("Expected notes SHA-256 must contain 64 hexadecimal digits")
            if notes_digest != expected_digest:
                raise SystemExit("Downloaded release notes digest does not match producer output")
        if args.github_output:
            _write_github_output(args.github_output, {"notes_sha256": notes_digest})
        print(f"Release notes bytes verified: {notes_digest}.")
        return 0
    if args.expected_notes_sha256 is not None:
        raise SystemExit("Expected notes SHA-256 requires --release-notes-file")

    if args.source_only:
        if args.tag is None and args.expected_source_commit is None:
            raise SystemExit("Source-only verification requires a tag or expected source identity")
        commit, tree = verify_source_checkout(
            Path(args.source_root),
            tag=args.tag,
            event_sha=args.event_sha,
            expected_commit=args.expected_source_commit,
            expected_tree=args.expected_source_tree,
        )
        if args.github_output:
            _write_github_output(
                args.github_output,
                {"source_commit": commit, "source_tree": tree},
            )
        print(f"Release source verified: {commit} ({tree}).")
        return 0

    if args.tag is None:
        raise SystemExit("Release version validation requires --tag")
    version = _validate_tag(args.tag)

    pyproject = tomllib.loads(Path(args.pyproject).read_text(encoding="utf-8"))
    python_version = pyproject["project"]["version"]
    frontend_version = json.loads(Path(args.package_json).read_text(encoding="utf-8"))["version"]

    if python_version != version:
        raise SystemExit(f"pyproject version mismatch: expected {version}, found {python_version}")
    if frontend_version != version:
        raise SystemExit(
            f"frontend package version mismatch: expected {version}, found {frontend_version}"
        )

    fragments_dir = resolve_release_fragments_dir(
        version,
        Path(args.release_fragments_root),
    )
    fragment_count, fragment_digest = release_fragment_identity(fragments_dir)
    if args.expected_fragment_count is not None and fragment_count != args.expected_fragment_count:
        raise SystemExit(
            "Release fragment count changed after staging: "
            f"expected {args.expected_fragment_count}, found {fragment_count}"
        )
    if args.expected_fragment_sha256 is not None:
        expected_digest = args.expected_fragment_sha256.lower()
        if _SHA256_PATTERN.fullmatch(expected_digest) is None:
            raise SystemExit("Expected fragment SHA-256 must contain 64 lowercase hexadecimal digits")
        if fragment_digest != expected_digest:
            raise SystemExit("Release fragment snapshot digest changed after staging")
    if (args.expected_fragment_count is None) != (args.expected_fragment_sha256 is None):
        raise SystemExit("Expected fragment count and digest must be supplied together")

    source_identity: tuple[str, str] | None = None
    if any(
        value is not None
        for value in (
            args.event_sha,
            args.expected_source_commit,
            args.expected_source_tree,
        )
    ):
        source_identity = verify_source_checkout(
            Path(args.source_root),
            event_sha=args.event_sha,
            expected_commit=args.expected_source_commit,
            expected_tree=args.expected_source_tree,
        )

    if args.github_output:
        values: dict[str, str | int] = {
            "version": version,
            "fragments_dir": str(fragments_dir.resolve()),
            "fragment_count": fragment_count,
            "fragment_sha256": fragment_digest,
        }
        if source_identity is not None:
            values["source_commit"], values["source_tree"] = source_identity
        _write_github_output(args.github_output, values)

    print(
        f"Release version {version} validated against Python/frontend metadata and "
        f"{fragment_count} fragment(s)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
