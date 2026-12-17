"""Small filesystem adapters for Foundry artifact-side I/O."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from os import PathLike
from pathlib import Path

type PathInput = str | PathLike[str]
type ArtifactPath = Path
StatResult = os.stat_result
CommandError = subprocess.SubprocessError


def path_text(path: PathInput) -> str:
    """Return the filesystem spelling, independent of display formatting."""
    return os.fspath(path)


def read_path_bytes(path: PathInput) -> bytes:
    """Read exact bytes from one caller-appointed filesystem path."""
    return Path(path).read_bytes()


def read_path_text(path: PathInput, *, encoding: str = "utf-8") -> str:
    """Read text from one caller-appointed filesystem path."""
    return Path(path).read_text(encoding=encoding)


def read_child_path_bytes(root: PathInput, relative_path: str) -> bytes:
    """Read exact bytes from one canonical relative path beneath ``root``."""
    return Path(root).joinpath(*_relative_parts(relative_path)).read_bytes()


def is_concrete_path(value: object) -> bool:
    """Report whether a value is a pathlib concrete Path instance."""
    return isinstance(value, Path)


def is_path_input(value: object) -> bool:
    """Report whether a value satisfies the filesystem path input contract."""
    return isinstance(value, (str, os.PathLike))


def is_path_class(value: object) -> bool:
    """Report whether a type object is the host pathlib concrete Path class."""
    return value is Path


def path_join(path: PathInput, *parts: str) -> str:
    """Join one path and relative components, returning a normalized spelling."""
    return Path(path).joinpath(*parts).as_posix()


def path_parent(path: PathInput) -> str:
    """Return a path's parent as a normalized spelling."""
    return Path(path).parent.as_posix()


def path_ancestor(path: PathInput, index: int) -> str:
    """Return one zero-based ancestor from a resolved path."""
    return Path(path).resolve().parents[index].as_posix()


def path_with_name(path: PathInput, name: str) -> str:
    """Replace one path's basename."""
    return Path(path).with_name(name).as_posix()


def path_name(path: PathInput) -> str:
    """Return one path's basename."""
    return Path(path).name


def path_suffix(path: PathInput) -> str:
    """Return one path's suffix."""
    return Path(path).suffix


def path_parts(path: PathInput) -> tuple[str, ...]:
    """Return path components using the host platform's path grammar."""
    return tuple(Path(path).parts)


def path_resolve(path: PathInput, *, strict: bool = False) -> str:
    """Resolve one path to its absolute canonical spelling."""
    return Path(path).resolve(strict=strict).as_posix()


def path_is_absolute(path: PathInput) -> bool:
    """Report whether one path spelling is absolute on this host."""
    return Path(path).is_absolute()


def path_exists(path: PathInput) -> bool:
    """Report whether one path currently exists."""
    return Path(path).exists()


def path_is_file(path: PathInput) -> bool:
    """Report whether one path currently names a regular file."""
    return Path(path).is_file()


def path_is_dir(path: PathInput) -> bool:
    """Report whether one path currently names a directory."""
    return Path(path).is_dir()


def path_is_symlink(path: PathInput) -> bool:
    """Report whether one path itself is a symbolic link."""
    return Path(path).is_symlink()


def path_relative_to(path: PathInput, root: PathInput) -> str:
    """Return the relative spelling of ``path`` beneath ``root``."""
    return Path(path).relative_to(Path(root)).as_posix()


def path_is_relative_to(path: PathInput, root: PathInput) -> bool:
    """Report whether ``path`` is equal to or contained by ``root``."""
    return Path(path).is_relative_to(Path(root))


def path_rglob(path: PathInput, pattern: str) -> tuple[str, ...]:
    """Enumerate matching descendants and return their path spellings."""
    return tuple(candidate.as_posix() for candidate in Path(path).rglob(pattern))


def path_stat(path: PathInput) -> StatResult:
    """Return one followed filesystem status record."""
    return Path(path).stat()


def realpath(path: PathInput) -> str:
    """Resolve symbolic links to a path spelling using the host filesystem."""
    return os.path.realpath(path)


def encode_filesystem_value(value: str) -> bytes:
    """Encode a path spelling with the host filesystem encoding."""
    return os.fsencode(value)


def filesystem_path_bytes(path: PathInput) -> bytes:
    """Encode a real path using the host filesystem encoding."""
    return os.fsencode(os.path.realpath(path))


def open_directory_fd(
    path: PathInput, *, no_follow: bool = False, require_directory: bool = False
) -> int:
    """Open a directory path using a close-on-exec read-only descriptor."""
    flags = os.O_RDONLY | os.O_CLOEXEC
    if require_directory:
        flags |= getattr(os, "O_DIRECTORY", 0)
    if no_follow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    return os.open(path, flags)


def open_readonly_file_at(directory_fd: int, relative_path: str) -> int:
    """Open a direct child without following a symbolic link."""
    flags = os.O_RDONLY | os.O_CLOEXEC | getattr(os, "O_NOFOLLOW", 0)
    return os.open(relative_path, flags, dir_fd=directory_fd)


def stat_fd(descriptor: int) -> StatResult:
    """Read the current status of an open descriptor."""
    return os.fstat(descriptor)


def stat_at(directory_fd: int, relative_path: str, *, follow_symlinks: bool = False) -> StatResult:
    """Read the status of one child relative to an open directory."""
    return os.stat(relative_path, dir_fd=directory_fd, follow_symlinks=follow_symlinks)


def read_fd(descriptor: int, size: int) -> bytes:
    """Read at most ``size`` bytes from an open descriptor."""
    return os.read(descriptor, size)


def readlink_at(directory_fd: int, relative_path: str) -> str:
    """Read a symbolic link relative to an open directory."""
    return os.readlink(relative_path, dir_fd=directory_fd)


def readlink_path(path: PathInput) -> str:
    """Read one symbolic link by path."""
    return os.readlink(path)


def close_fd(descriptor: int) -> None:
    """Close one filesystem descriptor."""
    os.close(descriptor)


def current_process_id() -> int:
    """Return the host process identifier for owner-capability fencing."""
    return os.getpid()


def register_at_fork(
    *,
    before: Callable[[], None] | None = None,
    after_in_parent: Callable[[], None] | None = None,
    after_in_child: Callable[[], None] | None = None,
) -> None:
    """Register lifecycle hooks that invalidate process-local resource claims."""
    os.register_at_fork(
        before=before, after_in_parent=after_in_parent, after_in_child=after_in_child
    )


def random_bytes(size: int) -> bytes:
    """Generate one nonce from the operating system's cryptographic source."""
    return os.urandom(size)


def git_executable_available() -> bool:
    """Report whether Git resolves to an absolute executable path."""
    executable = shutil.which("git")
    return executable is not None and Path(executable).is_absolute()


def run_git_text(root: PathInput, *arguments: str) -> str:
    """Run owner-fixed Git arguments and return stripped UTF-8 stdout."""
    executable = shutil.which("git")
    if executable is None or not Path(executable).is_absolute():
        raise OSError("git executable is not resolvable to an absolute path")
    completed = subprocess.run(  # noqa: S603 - fixed executable and owner-fixed argv
        [executable, *arguments],
        cwd=Path(root),
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return completed.stdout.strip()


def run_git_bytes(root: PathInput, *arguments: str) -> bytes:
    """Run owner-fixed Git arguments and return exact stdout bytes."""
    executable = shutil.which("git")
    if executable is None or not Path(executable).is_absolute():
        raise OSError("git executable is not resolvable to an absolute path")
    completed = subprocess.run(  # noqa: S603 - fixed executable and owner-fixed argv
        [executable, *arguments],
        cwd=Path(root),
        check=True,
        capture_output=True,
        timeout=10,
    )
    return completed.stdout


def git_is_ancestor(root: PathInput, older: str, newer: str) -> bool | None:
    """Return ancestry, or ``None`` when Git reports an indeterminate failure."""
    executable = shutil.which("git")
    if executable is None or not Path(executable).is_absolute():
        return None
    completed = subprocess.run(  # noqa: S603 - fixed executable and commit-id argv
        [executable, "merge-base", "--is-ancestor", older, newer],
        cwd=Path(root),
        check=False,
        capture_output=True,
        timeout=10,
    )
    if completed.returncode == 0:
        return True
    if completed.returncode == 1:
        return False
    return None


def _relative_parts(relative_path: str) -> tuple[str, ...]:
    if not isinstance(relative_path, str):
        raise TypeError("relative_path must be a string")
    parts = relative_path.split("/")
    if (
        not relative_path
        or relative_path.startswith("/")
        or "\\" in relative_path
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise ValueError("relative_path must be canonical and root-contained")
    return tuple(parts)
