"""Freeze unreleased fragments into an immutable versioned release snapshot."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from build_release_notes import load_fragments, validate_required_curated_sections

REQUIRED_CURATED_SECTIONS = ["compatibility", "migration", "api", "limitations"]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Stage a versioned release-fragment snapshot")
    parser.add_argument("--version", required=True, help="Release version without the leading v")
    parser.add_argument("--source-dir", default="policy-engine/release-fragments/unreleased")
    parser.add_argument(
        "--source-git-root",
        help="Stage only committed regular blobs from HEAD under the repository-relative source dir",
    )
    parser.add_argument("--release-root", default="policy-engine/_build/release-fragments")
    parser.add_argument(
        "--move",
        action="store_true",
        help="Move fragments out of the source directory instead of copying them.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing versioned snapshot directory.",
    )
    return parser.parse_args()


def _git_bytes(repo_root: Path, *args: str) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        stderr = getattr(exc, "stderr", b"")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        raise SystemExit(
            f"Cannot read committed release fragments from Git: {str(stderr).strip() or exc}"
        ) from exc
    return result.stdout


def _committed_fragments(repo_root: Path, source_dir: str) -> list[tuple[str, bytes, int, dict[str, Any]]]:
    """Read only regular top-level TOML blobs from the selected HEAD tree."""
    requested_path = Path(source_dir)
    if requested_path.is_absolute() or ".." in requested_path.parts:
        raise SystemExit("Git-backed release fragment source must be repository-relative")
    relative_dir = PurePosixPath(requested_path.as_posix())
    if not relative_dir.parts or relative_dir == PurePosixPath("."):
        raise SystemExit("Git-backed release fragment source directory is empty")

    tree_id_bytes = _git_bytes(
        repo_root,
        "rev-parse",
        "--verify",
        f"HEAD:{relative_dir.as_posix()}",
    )
    tree_id = tree_id_bytes.decode("ascii", errors="strict").strip()
    tree_type = _git_bytes(repo_root, "cat-file", "-t", tree_id).decode("ascii").strip()
    if tree_type != "tree":
        raise SystemExit(
            f"Committed release fragment source is not a Git tree: {relative_dir.as_posix()}"
        )

    records = _git_bytes(repo_root, "ls-tree", "-z", tree_id).split(b"\0")
    fragments: list[tuple[str, bytes, int, dict[str, Any]]] = []
    for record in records:
        if not record:
            continue
        try:
            header, raw_name = record.split(b"\t", maxsplit=1)
            raw_mode, raw_type, raw_oid = header.split(b" ", maxsplit=2)
            name = raw_name.decode("utf-8", errors="strict")
            oid = raw_oid.decode("ascii", errors="strict")
            mode = int(raw_mode, 8)
            object_type = raw_type.decode("ascii", errors="strict")
        except (UnicodeDecodeError, ValueError) as exc:
            raise SystemExit("Git release fragment tree has an invalid entry") from exc

        if not name.endswith(".toml"):
            # Preserve the existing top-level *.toml source contract; notes and
            # other tracked files in the directory are not release fragments.
            continue
        if mode not in {0o100644, 0o100755} or object_type != "blob":
            raise SystemExit(f"Committed release fragment is not a regular file: {name}")
        if any(char in name for char in "\r\n\t"):
            raise SystemExit(f"Unexpected entry in committed release fragment tree: {name!r}")

        content = _git_bytes(repo_root, "cat-file", "blob", oid)
        try:
            payload = tomllib.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise SystemExit(f"{relative_dir.as_posix()}/{name}: invalid UTF-8 TOML: {exc}") from exc
        payload["__path__"] = f"{relative_dir.as_posix()}/{name}"
        fragments.append((name, content, mode, payload))

    fragments.sort(key=lambda item: item[0])
    if not fragments:
        raise SystemExit(f"No committed release fragments found in {relative_dir.as_posix()}")
    validate_required_curated_sections(
        [fragment[3] for fragment in fragments],
        REQUIRED_CURATED_SECTIONS,
    )
    return fragments


def main() -> int:
    args = parse_args()
    if not args.version or Path(args.version).name != args.version or args.version in {".", ".."}:
        raise SystemExit("Release version must be a simple directory name")

    committed_files: list[tuple[str, bytes, int, dict[str, Any]]] | None = None
    if args.source_git_root:
        if args.move:
            raise SystemExit("--move is unavailable when staging committed Git source")
        repo_root = Path(args.source_git_root).resolve()
        if not repo_root.is_dir():
            raise SystemExit(f"Git source root does not exist: {repo_root}")
        committed_files = _committed_fragments(repo_root, args.source_dir)
        fragments = [fragment[3] for fragment in committed_files]
    else:
        source_dir = Path(args.source_dir).resolve()
        if not source_dir.exists():
            raise SystemExit(f"Source fragment directory does not exist: {source_dir}")
        fragments = load_fragments(source_dir)
        if not fragments:
            raise SystemExit(f"No unreleased fragments found in {source_dir}")
        validate_required_curated_sections(fragments, REQUIRED_CURATED_SECTIONS)

    target_dir = Path(args.release_root).resolve() / args.version
    if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
        raise SystemExit(f"Release snapshot target is not a regular directory: {target_dir}")
    if target_dir.exists():
        has_files = any(target_dir.glob("*.toml"))
        if has_files and not args.force:
            raise SystemExit(
                f"Release snapshot already exists for {args.version}: {target_dir}. "
                "Use --force to overwrite it."
            )
        if args.force:
            shutil.rmtree(target_dir)

    target_dir.mkdir(parents=True, exist_ok=True)
    if committed_files is not None:
        for name, content, mode, _payload in committed_files:
            destination = target_dir / name
            destination.write_bytes(content)
            destination.chmod(mode & 0o777)
    else:
        for fragment in fragments:
            source_path = Path(fragment["__path__"]).resolve()
            destination = target_dir / source_path.name
            if args.move:
                shutil.move(str(source_path), destination)
            else:
                shutil.copy2(source_path, destination)

    action = "Read committed" if committed_files is not None else "Moved" if args.move else "Copied"
    print(f"{action} {len(fragments)} release fragment(s) into {target_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
