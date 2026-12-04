"""Workspace path pinning.

Workspace roots are pinned once (``ROOT`` is resolved at process start) and every
path that reaches the filesystem is checked both lexically and physically:

* the workspace directory itself must be a real directory, never a symlink,
  junction or any other reparse point, and its real parent must be the pinned
  root;
* path components below the root may not contain symlinks/reparse points;
* reserved engine directories (``.git`` / ``.harness_git``) are rejected for
  caller supplied paths.

The helpers raise :class:`HarnessError` with ``path_escape`` (or
``workspace_not_found`` when a read-only lookup misses).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .models import HarnessError

_WORKSPACE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_RESERVED_COMPONENTS = frozenset({".git", ".harness_git"})
_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


def assert_workspace_id(workspace_id: str) -> None:
    if not _WORKSPACE_RE.match(workspace_id):
        raise HarnessError("invalid_argument", f"invalid workspace_id: {workspace_id!r}")


def pinned_root(raw: str | os.PathLike[str]) -> Path:
    """Resolve the deployment root once; all later checks are relative to it."""
    return Path(raw).expanduser().resolve()


def _is_reparse_point(path: Path) -> bool:
    try:
        stat_result = os.lstat(path)
    except OSError:
        return False
    if os.path.islink(path):
        return True
    attributes = getattr(stat_result, "st_file_attributes", 0)
    return bool(attributes & _WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT)


def is_reparse_point(path: Path) -> bool:
    return _is_reparse_point(path)


def _remove_tree_no_follow(path: Path) -> None:
    if _is_reparse_point(path):
        # Remove the link/junction itself; never descend into its target.
        try:
            os.rmdir(path)
        except OSError:
            path.unlink()
        return
    for child in list(path.iterdir()):
        if _is_reparse_point(child):
            try:
                os.rmdir(child)
            except OSError:
                child.unlink()
        elif child.is_dir():
            _remove_tree_no_follow(child)
        else:
            child.unlink()
    os.rmdir(path)


def assert_real_directory(root: Path, path: Path, *, code: str = "path_escape") -> None:
    """Require ``path`` to be a real directory whose real parent is ``root``."""
    root_real = Path(os.path.realpath(root))
    if _is_reparse_point(path):
        raise HarnessError(code, f"{path} must not be a symlink or reparse point")
    if not path.is_dir():
        raise HarnessError(code, f"{path} is not a directory")
    real = Path(os.path.realpath(path))
    if real != root_real and real.parent != root_real:
        raise HarnessError(code, f"{path} escapes pinned root {root_real}")


def ensure_workspace_dir(root: Path, workspace_id: str, *, create: bool) -> Path:
    """Return ``<root>/<workspace_id>`` after pinning checks.

    ``create=False`` reports ``workspace_not_found`` instead of creating the
    directory (used by read-only routes such as ``GET /diff``).
    """
    assert_workspace_id(workspace_id)
    root_real = Path(os.path.realpath(root))
    root_real.mkdir(parents=True, exist_ok=True, mode=0o700)
    candidate = root_real / workspace_id
    if os.path.lexists(candidate):
        assert_real_directory(root_real, candidate)
        return candidate
    if not create:
        raise HarnessError("workspace_not_found", f"workspace {workspace_id} not found")
    try:
        candidate.mkdir(mode=0o700)
    except FileExistsError:
        assert_real_directory(root_real, candidate)
        return candidate
    assert_real_directory(root_real, candidate)
    _chmod_private(candidate)
    return candidate


def _chmod_private(path: Path) -> None:
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _normalised_relative(rel_path: str) -> list[str]:
    raw = rel_path.replace("\\", "/").strip()
    if not raw:
        raise HarnessError("invalid_argument", "path must not be empty")
    if raw.startswith("/") or re.match(r"^[a-zA-Z]:", raw):
        raise HarnessError("path_escape", f"absolute paths are not allowed: {rel_path!r}")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            raise HarnessError("path_escape", f"path must not contain '..': {rel_path!r}")
        if part in _RESERVED_COMPONENTS:
            raise HarnessError("path_escape", f"path targets a reserved directory: {rel_path!r}")
        parts.append(part)
    if not parts:
        raise HarnessError("invalid_argument", "path must point to a file")
    return parts


def assert_no_symlink_components(root: Path, target: Path) -> None:
    """Reject symlink/reparse components between ``root`` and ``target``."""
    root_real = Path(os.path.realpath(root))
    try:
        relative = target.relative_to(root_real)
    except ValueError as exc:
        raise HarnessError("path_escape", f"{target} is outside {root_real}") from exc
    current = root_real
    for part in relative.parts:
        current = current / part
        if _is_reparse_point(current):
            raise HarnessError("path_escape", f"{current} is a symlink or reparse point")


def safe_relative_path(root: Path, rel_path: str, *, extra_denied: tuple[Path, ...] = ()) -> Path:
    """Resolve a caller supplied relative path and pin it under ``root``."""
    parts = _normalised_relative(rel_path)
    root_real = Path(os.path.realpath(root))
    target = root_real.joinpath(*parts)
    real = Path(os.path.realpath(target))
    if real != root_real and root_real not in real.parents:
        raise HarnessError("path_escape", f"path escapes workspace: {rel_path!r}")
    for denied in extra_denied:
        denied_real = Path(os.path.realpath(denied))
        if real == denied_real or denied_real in real.parents:
            raise HarnessError("path_escape", f"path targets engine metadata: {rel_path!r}")
    assert_no_symlink_components(root_real, target)
    return target


def assert_safe_leaf(root: Path, target: Path) -> None:
    """Re-check the leaf immediately before a write/delete (TOCTOU guard)."""
    assert_no_symlink_components(root, target)
    real = Path(os.path.realpath(target))
    root_real = Path(os.path.realpath(root))
    if real != root_real and root_real not in real.parents:
        raise HarnessError("path_escape", f"{target} escapes workspace")
    nofollow_check(target)


def nofollow_check(path: Path) -> None:
    """POSIX: open the existing leaf with ``O_NOFOLLOW`` to reject symlinks."""
    if os.name != "posix" or not os.path.lexists(path):
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise HarnessError("path_escape", f"{path} is a symlink or unreadable: {exc}") from exc
    else:
        os.close(descriptor)


def unlink_nofollow(target: Path) -> None:
    """Delete a leaf without following a symlinked parent (POSIX dir_fd)."""
    if os.name != "posix":
        target.unlink()
        return
    parent = target.parent
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dir_fd = os.open(parent, flags)
    except FileNotFoundError:
        target.unlink(missing_ok=True)
        return
    except OSError as exc:
        raise HarnessError("path_escape", f"{parent} is not a safe directory: {exc}") from exc
    try:
        try:
            os.unlink(target.name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
    finally:
        os.close(dir_fd)


def remove_workspace_tree(root: Path, workspace_id: str) -> None:
    """Remove one workspace subtree without ever following a link."""
    root_real = Path(os.path.realpath(root))
    target = root_real / workspace_id
    if not os.path.lexists(target):
        return
    assert_real_directory(root_real, target)
    assert_no_symlink_components(root_real, target)
    _remove_tree_no_follow(target)
