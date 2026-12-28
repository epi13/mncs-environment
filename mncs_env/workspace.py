"""Workspace discovery: repositories, revisions, worktrees, and work facts.

This module reports first-class workspace facts (dirty trees, unknown
branches, foreign worktrees, leases) and never mutates them. Protection
decisions consume these facts in `authority.py`; nothing here deletes,
resets, cleans, or checks out over anything.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .identity import digest_hex, local_project_resource

GIT_TIMEOUT_SECONDS = 3
MAX_PORCELAIN_LINES = 200
MAX_REPOS = 500
MAX_ROOT_DIRECTORIES = 64
MAX_CASE_VARIANT_DIRECTORIES = 512
WORKSPACE_SCAN_TIMEOUT_SECONDS = 10.0
CHECKOUT_OPERATION_LEASE_WAIT_SECONDS = 15.0
MAX_LOCAL_PROJECT_FILES = 10000
MAX_LOCAL_PROJECT_ENTRIES = 20000
MAX_LOCAL_PROJECT_BYTES = 512 * 1024 * 1024
MAX_LOCAL_PROJECT_FILE_BYTES = 128 * 1024 * 1024
LOCAL_PROJECT_REGISTRATION_KIND = "non-git-project"

# MNCS Control bind-mounts the configured host workspace at /workspace and
# exposes its host pathname inside the sandbox as a symlink to that mount.
# Environment normally rejects symlinked workspaces and checkouts; this one
# exact, verified mount alias is the exception needed to preserve the
# authenticated host path across the sandbox boundary.
CONTROL_WORKSPACE_MOUNT = Path("/workspace")

# One git resolution per process: every spawn otherwise pays a full PATH
# search of failed exec probes before reaching the real binary.
_GIT_BINARY: str | None = None


def _git_binary() -> str:
    global _GIT_BINARY
    if _GIT_BINARY is None:
        _GIT_BINARY = shutil.which("git") or "git"
    return _GIT_BINARY


def git_binary() -> str:
    """Process-wide resolved git executable (no per-spawn PATH search)."""
    return _git_binary()


# Per-process inspection cache. Entry consults the same checkouts from
# many passes; the facts are re-observed after every in-process mutation
# (see invalidate_repo_facts), so sharing them cannot hide our own writes.
# Mutation boundaries and change detectors must bypass the cache with
# _refresh=True: cached git flags are never a mutation lease.
_inspect_cache: dict[str, RepoState | None] = {}
_quick_cache: dict[str, dict[str, Any] | None] = {}


def invalidate_repo_facts(path: Path | str) -> None:
    """Drop cached facts for one checkout after mutating it."""
    try:
        key = str(Path(path).resolve())
    except OSError:
        return
    _inspect_cache.pop(key, None)
    _quick_cache.pop(key, None)

MAIN_BRANCHES = {"main", "master"}


class WorkspaceResolutionError(ValueError):
    """Raised when a workspace cannot be resolved within safe bounds."""

    def __init__(self, message: str, *, diagnostics: dict[str, Any] | None = None):
        super().__init__(message)
        self.diagnostics = diagnostics or {}


@contextmanager
def checkout_operation_lease(
    path: Path | str,
    *,
    wait_seconds: float = CHECKOUT_OPERATION_LEASE_WAIT_SECONDS,
):
    """Serialize one Environment-mediated mutation of a checkout.

    The lease is an advisory kernel directory lock. It creates no lock file or
    persistent owner record and is released on normal return, exceptions, or
    process exit. It coordinates callers that use this Environment primitive;
    it does not fence direct filesystem or Git activity outside Environment.
    """
    import fcntl

    if (type(wait_seconds) not in (int, float) or wait_seconds < 0
            or wait_seconds > 300):
        raise ValueError("checkout operation lease wait must be from 0 to 300 seconds")
    directory_flag = getattr(os, "O_DIRECTORY", None)
    if not isinstance(directory_flag, int):
        raise WorkspaceResolutionError(
            "checkout operation leases require directory-lock support"
        )
    try:
        resolved = Path(path).resolve(strict=True)
        descriptor = os.open(resolved, os.O_RDONLY | directory_flag)
    except (OSError, RuntimeError, ValueError) as error:
        raise WorkspaceResolutionError(
            "selected checkout cannot be opened for an operation lease",
            diagnostics={"error": type(error).__name__},
        ) from None

    acquired = False
    held_since: float | None = None
    started = time.monotonic()
    try:
        opened_identity = os.fstat(descriptor)
    except OSError as error:
        os.close(descriptor)
        raise WorkspaceResolutionError(
            "selected checkout operation lease descriptor is unavailable",
            diagnostics={"error": type(error).__name__},
        ) from None
    lease = {
        "kind": "checkout-directory-flock",
        "scope": "one-provider-invocation",
        "status": "acquiring",
    }
    try:
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                held_since = time.monotonic()
                break
            except BlockingIOError:
                waited = time.monotonic() - started
                if waited >= wait_seconds:
                    raise WorkspaceResolutionError(
                        "selected checkout is busy with another Environment-mediated effect; retry or use an isolated worktree",
                        diagnostics={
                            "status": "operation-lease-busy",
                            "waited_ms": int(waited * 1000),
                        },
                    ) from None
                time.sleep(min(0.025, max(0.0, wait_seconds - waited)))
        current_identity = os.stat(resolved)
        if ((opened_identity.st_dev, opened_identity.st_ino)
                != (current_identity.st_dev, current_identity.st_ino)):
            raise WorkspaceResolutionError(
                "selected checkout changed while acquiring its operation lease",
                diagnostics={"status": "checkout-identity-changed"},
            )
        lease.update({
            "status": "held",
            "waited_ms": int((time.monotonic() - started) * 1000),
            "releases_on": "result-publication-or-process-exit",
        })
        yield lease
    finally:
        if acquired:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)
            lease["status"] = "released"
            if held_since is not None:
                lease["held_ms"] = int((time.monotonic() - held_since) * 1000)
        else:
            os.close(descriptor)


def _is_control_workspace_mount(path: Path) -> bool:
    """Return whether path is the active Control workspace mount point."""
    try:
        return (
            path == CONTROL_WORKSPACE_MOUNT
            and path.is_dir()
            and path.is_mount()
            and path.resolve(strict=True) == path
        )
    except OSError:
        return False


def resolve_control_workspace_alias(path: str | Path) -> Path:
    """Resolve a canonical path or Control's exact mounted-workspace alias.

    Control presents the authorized host workspace inside its sandbox through
    a symlink to the bind mount at ``/workspace``. Accept that alias only when
    its symlink target is exactly the active mount and every remaining path
    component is canonical. All other symlink paths remain rejected.
    """
    absolute = Path(os.path.abspath(Path(path).expanduser()))
    try:
        resolved = absolute.resolve(strict=True)
    except OSError as error:
        raise ValueError("workspace path is unavailable") from error
    if absolute == resolved:
        return resolved

    cursor = absolute
    suffix: list[str] = []
    while cursor != cursor.parent:
        if cursor.is_symlink():
            try:
                target = Path(os.readlink(cursor))
            except OSError as error:
                raise ValueError("workspace path traverses a symbolic link") from error
            if target != CONTROL_WORKSPACE_MOUNT:
                raise ValueError("workspace path traverses a symbolic link")
            mount = CONTROL_WORKSPACE_MOUNT
            if not _is_control_workspace_mount(mount):
                raise ValueError("Control workspace alias has no verified mount")
            candidate = mount.joinpath(*reversed(suffix))
            try:
                canonical_candidate = candidate.resolve(strict=True)
            except OSError as error:
                raise ValueError("workspace alias target is unavailable") from error
            if canonical_candidate != candidate or canonical_candidate != resolved:
                raise ValueError("workspace alias target traverses a symbolic link")
            return canonical_candidate
        suffix.append(cursor.name)
        cursor = cursor.parent
    raise ValueError("workspace path is not canonical")


def _git(
    repo: Path,
    *args: str,
    deadline: float | None = None,
) -> subprocess.CompletedProcess[str] | None:
    timeout = GIT_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return None
    try:
        return subprocess.run(
            [_git_binary(), "-C", str(repo), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _manifest(repo: Path) -> dict[str, Any] | None:
    path = repo / ".mncs" / "project.json"
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def local_project_registration(repo: Path) -> dict[str, str] | None:
    """Return an explicit non-Git Environment registration, if well formed.

    A project manifest alone is not enough to admit an ordinary directory.
    The registration is an explicit owner declaration and supplies an
    identity that remains stable as the project's contents change.
    """
    root = Path(repo)
    if root.is_symlink() or not root.is_dir():
        return None
    marker = root / ".git"
    if marker.exists() or marker.is_symlink():
        return None
    metadata = root / ".mncs"
    manifest_path = metadata / "project.json"
    if metadata.is_symlink() or manifest_path.is_symlink():
        return None
    try:
        before = manifest_path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_size > 4 * 1024 * 1024):
            return None
        descriptor = os.open(manifest_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(descriptor)
        if ((opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)
                or opened.st_size > 4 * 1024 * 1024):
            os.close(descriptor)
            return None
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            payload = json.load(stream)
        after = manifest_path.lstat()
        if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)):
            return None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    manifest = payload if isinstance(payload, dict) else None
    registration = manifest.get("environment_registration") if manifest else None
    if not isinstance(registration, dict):
        return None
    if registration.get("kind") != LOCAL_PROJECT_REGISTRATION_KIND:
        return None
    repository = manifest.get("repository")
    identity = registration.get("identity")
    if (not isinstance(repository, str) or not repository.strip()
            or len(repository) > 128
            or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
                   for ch in repository)
            or not repository[0].isalnum()
            or not isinstance(identity, str) or not identity.strip()
            or len(identity) > 256
            or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:._/-"
                   for ch in identity)
            or not identity[0].isalnum()):
        return None
    return {"repository": repository, "identity": identity}


def local_project_tree_facts(repo: Path) -> dict[str, Any]:
    """Hash one bounded, symlink-safe tree for a registered local project.

    Symlinks are recorded as links and never followed. Relative links that
    resolve outside the project are rejected. Nested Git repositories and
    explicitly registered local projects are recorded as boundary markers
    and not traversed, so one project's identity cannot absorb another's
    contents.
    """
    root = Path(repo)
    try:
        absolute_root = Path(os.path.abspath(root))
        resolved_root = absolute_root.resolve(strict=True)
    except OSError as error:
        raise WorkspaceResolutionError(
            "registered local project is unavailable",
            diagnostics={"code": "local-project-unavailable", "path": str(root),
                         "error": type(error).__name__},
        ) from None
    if absolute_root != resolved_root or not resolved_root.is_dir():
        raise WorkspaceResolutionError(
            "registered local project root is not canonical",
            diagnostics={"code": "local-project-path-invalid", "path": str(root)},
        )
    registration = local_project_registration(resolved_root)
    if registration is None:
        raise WorkspaceResolutionError(
            "directory does not carry a valid explicit non-Git Environment registration",
            diagnostics={"code": "local-project-unregistered", "path": str(root)},
        )

    entries: list[dict[str, Any]] = []
    total_bytes = 0
    file_count = 0
    entry_count = 0
    pending = [resolved_root]
    directory_state: dict[Path, tuple[int, int, int, int]] = {}
    while pending:
        directory = pending.pop()
        try:
            directory_before = directory.lstat()
            if not stat.S_ISDIR(directory_before.st_mode):
                raise OSError("directory identity changed")
            directory_state[directory] = (
                directory_before.st_dev, directory_before.st_ino,
                directory_before.st_mtime_ns, directory_before.st_ctime_ns,
            )
            with os.scandir(directory) as iterator:
                children = []
                for child in iterator:
                    entry_count += 1
                    if entry_count > MAX_LOCAL_PROJECT_ENTRIES:
                        raise WorkspaceResolutionError(
                            "registered local project exceeds its entry observation bound",
                            diagnostics={"code": "local-project-tree-too-large",
                                         "max_entries": MAX_LOCAL_PROJECT_ENTRIES},
                        )
                    children.append(child)
            children.sort(key=lambda item: item.name)
        except WorkspaceResolutionError:
            raise
        except OSError as error:
            raise WorkspaceResolutionError(
                "registered local project tree could not be read",
                diagnostics={"code": "local-project-tree-unreadable",
                             "path": str(directory), "error": type(error).__name__},
            ) from None
        for child in children:
            path = Path(child.path)
            relative = path.relative_to(resolved_root).as_posix()
            try:
                before = path.lstat()
            except OSError as error:
                raise WorkspaceResolutionError(
                    "registered local project changed while it was being observed",
                    diagnostics={"code": "local-project-tree-raced", "path": relative,
                                 "error": type(error).__name__},
                ) from None
            if stat.S_ISLNK(before.st_mode):
                target = os.readlink(path)
                if os.path.isabs(target):
                    raise WorkspaceResolutionError(
                        "registered local project contains an absolute symbolic link",
                        diagnostics={"code": "local-project-symlink-escape", "path": relative},
                    )
                resolved_target = (path.parent / target).resolve(strict=False)
                try:
                    resolved_target.relative_to(resolved_root)
                except ValueError:
                    raise WorkspaceResolutionError(
                        "registered local project symbolic link escapes its boundary",
                        diagnostics={"code": "local-project-symlink-escape", "path": relative},
                    ) from None
                entries.append({"path": relative, "kind": "symlink", "target": target})
                continue
            if stat.S_ISDIR(before.st_mode):
                if child.name == ".git":
                    entries.append({"path": relative, "kind": "git-boundary"})
                    continue
                nested_registration = local_project_registration(path)
                if nested_registration is not None:
                    entries.append({"path": relative, "kind": "local-project-boundary",
                                    "identity": nested_registration["identity"],
                                    "repository": nested_registration["repository"]})
                    continue
                entries.append({"path": relative, "kind": "directory",
                                "mode": stat.S_IMODE(before.st_mode)})
                pending.append(path)
                continue
            if not stat.S_ISREG(before.st_mode):
                raise WorkspaceResolutionError(
                    "registered local project contains a special file",
                    diagnostics={"code": "local-project-file-type-invalid", "path": relative},
                )
            if before.st_size > MAX_LOCAL_PROJECT_FILE_BYTES:
                raise WorkspaceResolutionError(
                    "registered local project file exceeds its per-file observation bound",
                    diagnostics={"code": "local-project-tree-too-large", "path": relative,
                                 "max_file_bytes": MAX_LOCAL_PROJECT_FILE_BYTES},
                )
            file_count += 1
            total_bytes += before.st_size
            if file_count > MAX_LOCAL_PROJECT_FILES or total_bytes > MAX_LOCAL_PROJECT_BYTES:
                raise WorkspaceResolutionError(
                    "registered local project exceeds its tree observation bound",
                    diagnostics={"code": "local-project-tree-too-large",
                                 "file_count": file_count, "total_bytes": total_bytes,
                                 "max_files": MAX_LOCAL_PROJECT_FILES,
                                 "max_total_bytes": MAX_LOCAL_PROJECT_BYTES},
                )
            digest = hashlib.sha256()
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                descriptor = os.open(path, flags)
                opened = os.fstat(descriptor)
                if (not stat.S_ISREG(opened.st_mode)
                        or (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino)):
                    os.close(descriptor)
                    raise OSError("file identity changed")
                with os.fdopen(descriptor, "rb") as stream:
                    read_bytes = 0
                    while True:
                        chunk = stream.read(1024 * 1024)
                        if not chunk:
                            break
                        read_bytes += len(chunk)
                        if read_bytes > MAX_LOCAL_PROJECT_FILE_BYTES:
                            raise OSError("file grew beyond its observation bound")
                        digest.update(chunk)
                    after = os.fstat(stream.fileno())
                current = path.lstat()
                if ((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
                        != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                        or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                        != (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                        or read_bytes != before.st_size):
                    raise OSError("file changed during observation")
            except OSError as error:
                raise WorkspaceResolutionError(
                    "registered local project changed or became unreadable during observation",
                    diagnostics={"code": "local-project-tree-raced", "path": relative,
                                 "error": type(error).__name__},
                ) from None
            entries.append({"path": relative, "kind": "file",
                            "mode": stat.S_IMODE(before.st_mode),
                            "size": before.st_size, "sha256": digest.hexdigest()})
    for directory, expected_state in directory_state.items():
        try:
            current = directory.lstat()
        except OSError as error:
            raise WorkspaceResolutionError(
                "registered local project changed while its tree was being observed",
                diagnostics={"code": "local-project-tree-raced",
                             "path": str(directory.relative_to(resolved_root) or "."),
                             "error": type(error).__name__},
            ) from None
        current_state = (current.st_dev, current.st_ino,
                         current.st_mtime_ns, current.st_ctime_ns)
        if not stat.S_ISDIR(current.st_mode) or current_state != expected_state:
            relative = directory.relative_to(resolved_root).as_posix() or "."
            raise WorkspaceResolutionError(
                "registered local project directory changed while its tree was being observed",
                diagnostics={"code": "local-project-tree-raced", "path": relative},
            )
    entries.sort(key=lambda item: item["path"])
    tree_digest = digest_hex({"schema": "mncs.local-project-tree/1",
                              "registration": registration, "entries": entries}, length=64)
    return {"content_digest": "sha256:" + tree_digest,
            "content_file_count": file_count, "content_byte_count": total_bytes,
            "content_entry_count": entry_count,
            "project_identity": registration["identity"],
            "repository": registration["repository"]}


def read_registered_local_project_file(
    project: str | Path,
    relative_path: str,
    *,
    max_bytes: int = MAX_LOCAL_PROJECT_FILE_BYTES,
) -> bytes:
    """Read one bounded regular file without following any symbolic link.

    The caller is responsible for validating the registered project's tree
    identity before and after a group of reads. This helper owns the stricter
    file boundary: every path component is opened relative to a directory
    descriptor with ``O_NOFOLLOW``, so an artifact path cannot escape through
    a symlink even if the project tree contains an otherwise in-bound link.
    """
    try:
        relative_path_size = (
            len(relative_path.encode("utf-8"))
            if isinstance(relative_path, str) else 0
        )
    except UnicodeEncodeError:
        relative_path_size = 1025
    if (not isinstance(relative_path, str) or not relative_path
            or relative_path_size > 1024
            or relative_path.startswith(("/", "~")) or "\\" in relative_path
            or "\x00" in relative_path
            or any(part in ("", ".", "..", ".git")
                   for part in relative_path.split("/"))):
        raise WorkspaceResolutionError(
            "registered local project file path must be normalized and relative",
            diagnostics={"code": "local-project-file-path-invalid"},
        )
    if (type(max_bytes) is not int or not 0 <= max_bytes
            <= MAX_LOCAL_PROJECT_FILE_BYTES):
        raise ValueError(
            f"registered local project file read limit must be between 0 and "
            f"{MAX_LOCAL_PROJECT_FILE_BYTES} bytes"
        )

    raw_root = Path(project).expanduser()
    absolute_root = Path(os.path.abspath(raw_root))
    try:
        resolved_root = absolute_root.resolve(strict=True)
    except OSError as error:
        raise WorkspaceResolutionError(
            "registered local project is unavailable",
            diagnostics={"code": "local-project-unavailable",
                         "error": type(error).__name__},
        ) from None
    if absolute_root != resolved_root:
        raise WorkspaceResolutionError(
            "registered local project path traverses a symbolic link",
            diagnostics={"code": "local-project-path-invalid"},
        )
    if local_project_registration(resolved_root) is None:
        raise WorkspaceResolutionError(
            "selected directory is not an explicitly registered non-Git project",
            diagnostics={"code": "local-project-unregistered"},
        )

    directory_flag = getattr(os, "O_DIRECTORY", None)
    nofollow_flag = getattr(os, "O_NOFOLLOW", None)
    if not isinstance(directory_flag, int) or not isinstance(nofollow_flag, int):
        raise WorkspaceResolutionError(
            "registered local project reads require no-follow directory support",
            diagnostics={"code": "local-project-safe-open-unavailable"},
        )
    directory_flags = os.O_RDONLY | directory_flag | nofollow_flag
    opened_directories: list[int] = []
    try:
        current_fd = os.open(os.sep, directory_flags)
        opened_directories.append(current_fd)
        for component in resolved_root.parts[1:]:
            next_fd = os.open(component, directory_flags, dir_fd=current_fd)
            opened_directories.append(next_fd)
            current_fd = next_fd

        root_fd = current_fd
        root_stat = os.fstat(root_fd)
        if not stat.S_ISDIR(root_stat.st_mode):
            raise OSError("registered local project root is not a directory")

        relative_parts = relative_path.split("/")
        parent_fd = root_fd
        for index, component in enumerate(relative_parts[:-1]):
            candidate = resolved_root.joinpath(*relative_parts[:index + 1])
            if local_project_registration(candidate) is not None:
                raise WorkspaceResolutionError(
                    "registered local project artifact path crosses a nested project boundary",
                    diagnostics={"code": "local-project-boundary-invalid",
                                 "path": "/".join(relative_parts[:index + 1])},
                )
            child_fd = os.open(component, directory_flags, dir_fd=parent_fd)
            opened_directories.append(child_fd)
            if not stat.S_ISDIR(os.fstat(child_fd).st_mode):
                raise OSError("artifact parent is not a directory")
            parent_fd = child_fd

        leaf = relative_parts[-1]
        descriptor = os.open(
            leaf, os.O_RDONLY | nofollow_flag, dir_fd=parent_fd,
        )
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                raise OSError("artifact is not a regular file")
            if before.st_size > max_bytes:
                raise WorkspaceResolutionError(
                    "registered local project artifact exceeds its read bound",
                    diagnostics={"code": "local-project-file-too-large",
                                 "max_bytes": max_bytes},
                )
            chunks = bytearray()
            while len(chunks) <= max_bytes:
                chunk = os.read(descriptor, min(64 * 1024, max_bytes + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            after = os.fstat(descriptor)
            current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            expected = (
                before.st_dev, before.st_ino, before.st_size,
                before.st_mtime_ns, before.st_ctime_ns,
            )
            if (len(chunks) > max_bytes
                    or len(chunks) != before.st_size
                    or (after.st_dev, after.st_ino, after.st_size,
                        after.st_mtime_ns, after.st_ctime_ns) != expected
                    or (current.st_dev, current.st_ino, current.st_size,
                        current.st_mtime_ns, current.st_ctime_ns) != expected
                    or not stat.S_ISREG(current.st_mode)):
                raise WorkspaceResolutionError(
                    "registered local project artifact changed during its read",
                    diagnostics={"code": "local-project-file-raced",
                                 "path": relative_path},
                )
            return bytes(chunks)
        finally:
            os.close(descriptor)
    except WorkspaceResolutionError:
        raise
    except OSError as error:
        code = "local-project-file-unavailable"
        if error.errno == errno.ELOOP:
            code = "local-project-file-symlink"
        raise WorkspaceResolutionError(
            "registered local project artifact could not be read safely",
            diagnostics={"code": code, "path": relative_path,
                         "error": type(error).__name__},
        ) from None
    finally:
        for descriptor in reversed(opened_directories):
            try:
                os.close(descriptor)
            except OSError:
                pass


def verify_registered_local_project(
    project: str | Path,
    *,
    repository: str | None = None,
    workspace_root: str | Path | None = None,
    expected_project_identity: str | None = None,
    expected_content_digest: str | None = None,
) -> dict[str, Any]:
    """Verify explicit local-project admission and return fresh tree identity."""
    raw = Path(project).expanduser()
    absolute = Path(os.path.abspath(raw))
    try:
        resolved = absolute.resolve(strict=True)
    except OSError as error:
        raise WorkspaceResolutionError(
            "registered local project is unavailable",
            diagnostics={"code": "local-project-unavailable", "path": str(raw),
                         "error": type(error).__name__},
        ) from None
    if absolute != resolved:
        raise WorkspaceResolutionError(
            "registered local project path traverses a symbolic link",
            diagnostics={"code": "local-project-path-invalid", "path": str(raw)},
        )
    registration = local_project_registration(resolved)
    if registration is None:
        raise WorkspaceResolutionError(
            "selected directory is not an explicitly registered non-Git project",
            diagnostics={"code": "local-project-unregistered", "path": str(resolved)},
        )
    actual_repository = registration["repository"]
    if repository is not None and repository != actual_repository:
        raise WorkspaceResolutionError(
            "local project manifest identity does not match the selected repository",
            diagnostics={"code": "local-project-identity-mismatch", "path": str(resolved),
                         "repository": repository, "manifest_repository": actual_repository},
        )
    if (expected_project_identity is not None
            and registration["identity"] != expected_project_identity):
        raise WorkspaceResolutionError(
            "local project registration identity changed",
            diagnostics={"code": "local-project-identity-changed", "path": str(resolved),
                         "expected_identity": expected_project_identity,
                         "observed_identity": registration["identity"]},
        )
    if workspace_root is None:
        raw_workspace = resolved.parent
    else:
        raw_workspace = Path(workspace_root).expanduser()
    absolute_workspace = Path(os.path.abspath(raw_workspace))
    try:
        canonical_workspace = absolute_workspace.resolve(strict=True)
    except OSError as error:
        raise WorkspaceResolutionError(
            "authorized local-project workspace is unavailable",
            diagnostics={"code": "workspace-missing", "root": str(raw_workspace),
                         "error": type(error).__name__},
        ) from None
    if absolute_workspace != canonical_workspace or not canonical_workspace.is_dir():
        raise WorkspaceResolutionError(
            "authorized local-project workspace is not canonical",
            diagnostics={"code": "workspace-symlink", "root": str(raw_workspace)},
        )
    try:
        observed_path = resolved.relative_to(canonical_workspace).as_posix()
    except ValueError:
        raise WorkspaceResolutionError(
            "registered local project escapes the authorized workspace",
            diagnostics={"code": "local-project-boundary-escape", "path": str(resolved),
                         "workspace_root": str(canonical_workspace)},
        ) from None
    if len(Path(observed_path).parts) != 1:
        raise WorkspaceResolutionError(
            "registered local projects must be immediate children of their workspace",
            diagnostics={"code": "local-project-boundary-invalid", "path": str(resolved),
                         "workspace_root": str(canonical_workspace)},
        )
    tree = local_project_tree_facts(resolved)
    if (expected_content_digest is not None
            and tree["content_digest"] != expected_content_digest):
        raise WorkspaceResolutionError(
            "registered local project content changed since its recorded observation",
            diagnostics={"code": "local-project-content-changed", "path": str(resolved),
                         "expected_content_digest": expected_content_digest,
                         "observed_content_digest": tree["content_digest"]},
        )
    return {
        "repository": actual_repository,
        "path": str(resolved),
        "workspace_root": str(canonical_workspace),
        "repository_root": str(resolved),
        "version_control": "none",
        "branch": None,
        "head": None,
        "manifest_identity": digest_hex({
            "kind": LOCAL_PROJECT_REGISTRATION_KIND,
            "repository": actual_repository,
            "project_identity": registration["identity"],
        }),
        "project_identity": registration["identity"],
        "checkout_identity": "local-checkout:" + digest_hex({
            "repository": actual_repository,
            "project_identity": registration["identity"],
            "observed_path": observed_path,
        }),
        "git_common_directory_identity": local_project_resource(actual_repository, registration["identity"]),
        "observed_path": observed_path,
        **tree,
    }


def campaign_checkout(path: Path) -> tuple[str, str, str | None, int] | None:
    """Observe one Git checkout without enumerating its sibling worktrees."""
    marker = path / ".git"
    if not marker.exists():
        return None
    revision = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir",
                    "HEAD", "--symbolic-full-name", "HEAD")
    if revision is None or revision.returncode != 0:
        return None
    fields = revision.stdout.splitlines()
    if len(fields) != 3:
        return None
    common, head, ref = fields
    if (not Path(common).is_absolute() or len(head) not in (40, 64)
            or any(ch not in "0123456789abcdef" for ch in head)
            or not (ref == "HEAD" or ref.startswith("refs/heads/"))):
        return None
    status = _git(path, "status", "--porcelain=v1", "-uall")
    if status is None or status.returncode != 0:
        return None
    lines = _filtered_porcelain_names(
        [line for line in status.stdout.splitlines() if line.strip()])
    branch = None if ref == "HEAD" else ref.removeprefix("refs/heads/")
    return common, head, branch, min(len(lines), MAX_PORCELAIN_LINES)


def _porcelain(
    repo: Path,
    *,
    deadline: float | None = None,
) -> tuple[list[str], bool]:
    completed = _git(repo, "status", "--porcelain=v1", "-uall", deadline=deadline)
    if completed is None or completed.returncode != 0:
        return [], False
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    # Managed worktree infrastructure is control-plane bookkeeping, like
    # .git itself: it must not mark the main checkout dirty. Worktrees
    # are observed as their own records.
    lines = _filtered_porcelain_names(lines)
    truncated = len(lines) > MAX_PORCELAIN_LINES
    return lines[:MAX_PORCELAIN_LINES], truncated


def _worktrees(
    repo: Path,
    *,
    deadline: float | None = None,
) -> list[dict[str, str]]:
    completed = _git(repo, "worktree", "list", "--porcelain", "-z", deadline=deadline)
    if completed is None or completed.returncode != 0:
        completed = _git(repo, "worktree", "list", "--porcelain", deadline=deadline)
        if completed is None or completed.returncode != 0:
            return []
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    fields = (completed.stdout.split("\x00") if "\x00" in completed.stdout
              else completed.stdout.splitlines())
    for field in fields:
        if not field:
            if current:
                entries.append(current)
                current = {}
        elif field.startswith("worktree "):
            if current:
                entries.append(current)
            current = {"path": field.removeprefix("worktree ")}
        elif field.startswith("HEAD "):
            current["head"] = field[len("HEAD "):]
        elif field.startswith("branch "):
            current["branch"] = field[len("branch "):]
        elif field == "bare":
            current["bare"] = "true"
        elif field == "detached":
            current["detached"] = "true"
        elif field.startswith("locked"):
            current["locked"] = field[len("locked"):].strip() or "true"
        elif field.startswith("prunable"):
            current["prunable"] = field[len("prunable"):].strip() or "true"
    if current:
        entries.append(current)
    return entries


def _registered_worktree_alias_matches(
    checkout: Path,
    repository_root: Path,
    common_directory: Path,
    git_directory: Path,
    registered_path: str,
) -> bool:
    """Match a Git worktree through a verified mount-namespace path alias.

    Control can expose the selected checkout under a scoped ``/workspace``
    path while the linked-worktree registry retains the host checkout path.
    In that case, lexical path equality is unavailable. Git's per-worktree
    admin directory and reciprocal ``gitdir`` record still identify one
    registered checkout; the path relative to its repository root must also
    agree on both sides of the alias.
    """
    git_file = checkout / ".git"
    if git_file.is_symlink() or not git_file.is_file():
        return False
    try:
        git_file_lines = git_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    if len(git_file_lines) != 1:
        return False
    prefix, separator, raw_git_directory = git_file_lines[0].partition(":")
    raw_git_directory = raw_git_directory.strip()
    if prefix != "gitdir" or not separator or not raw_git_directory:
        return False

    host_git_directory = Path(raw_git_directory)
    if not host_git_directory.is_absolute():
        return False
    normalized_host_git_directory = Path(os.path.abspath(host_git_directory))
    if normalized_host_git_directory != host_git_directory:
        return False
    if (
        host_git_directory.parent.name != "worktrees"
        or host_git_directory.parent.parent.name != ".git"
    ):
        return False
    host_repository_root = host_git_directory.parents[2]
    if host_repository_root.name != repository_root.name:
        return False

    worktrees_root = common_directory / "worktrees"
    try:
        relative_admin = git_directory.relative_to(worktrees_root)
        absolute_registered_path = Path(os.path.abspath(registered_path))
        checkout_relative = checkout.relative_to(repository_root)
        registered_relative = absolute_registered_path.relative_to(host_repository_root)
    except (OSError, ValueError):
        return False
    if (
        len(relative_admin.parts) != 1
        or relative_admin.name != host_git_directory.name
        or checkout_relative != registered_relative
        or str(absolute_registered_path) != registered_path
    ):
        return False

    admin_directory = worktrees_root / relative_admin
    admin_backlink = admin_directory / "gitdir"
    if (
        worktrees_root.is_symlink()
        or admin_directory.is_symlink()
        or admin_backlink.is_symlink()
        or not admin_backlink.is_file()
    ):
        return False
    try:
        raw_backlink = admin_backlink.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    backlink = Path(raw_backlink)
    return (
        backlink.is_absolute()
        and Path(os.path.abspath(backlink)) == backlink
        and backlink == absolute_registered_path / ".git"
    )


def verify_registered_checkout(
    checkout: str | Path,
    *,
    repository: str | None = None,
    workspace_root: str | Path | None = None,
    expected_repository_root: str | Path | None = None,
    expected_branch: str | None = None,
    expected_head: str | None = None,
    expected_content_digest: str | None = None,
    expected_project_identity: str | None = None,
    allow_repository_root_ancestor: bool = False,
) -> dict[str, Any]:
    """Verify one canonical, registered Git checkout inside an authorized workspace.

    Git's common directory and worktree registry are the source of checkout
    identity. Directory layout is intentionally not part of the identity, so
    nested registered worktrees work while symlink aliases, unrelated clones,
    and forged MNCS manifests remain rejected. When explicitly enabled, the
    authorized workspace may itself be nested inside the registered
    repository; the checkout must still remain inside that workspace.
    """

    def reject(
        message: str,
        code: str = "working-checkout-unavailable",
        **details: Any,
    ) -> None:
        raise WorkspaceResolutionError(
            message,
            diagnostics={
                "code": code,
                "path": str(checkout),
                **({"repository": repository} if repository else {}),
                **details,
            },
        )

    raw_checkout = Path(checkout).expanduser()
    try:
        absolute_checkout = Path(os.path.abspath(raw_checkout))
        resolved_checkout = absolute_checkout.resolve(strict=True)
    except OSError as error:
        reject(f"Git checkout is unavailable: {error}")
    if absolute_checkout != resolved_checkout:
        reject("Git checkout path traverses a symbolic link")
    if not resolved_checkout.is_dir():
        reject("Git checkout is not a directory")

    git_marker = resolved_checkout / ".git"
    if not git_marker.exists() and not git_marker.is_symlink():
        try:
            observed_local = verify_registered_local_project(
                resolved_checkout,
                repository=repository,
                workspace_root=workspace_root,
                expected_project_identity=expected_project_identity,
                expected_content_digest=expected_content_digest,
            )
        except WorkspaceResolutionError as error:
            reject(str(error), **error.diagnostics)
        if expected_repository_root is not None:
            try:
                expected_root_raw = Path(expected_repository_root).expanduser()
                expected_root = Path(os.path.abspath(expected_root_raw)).resolve(strict=True)
            except OSError as error:
                reject(f"expected local project root is unavailable: {error}")
            if Path(expected_repository_root).is_symlink() or expected_root != resolved_checkout:
                reject("local project identity does not match the selected project root")
        if expected_branch not in (None, "") or expected_head not in (None, ""):
            reject("non-Git project cannot satisfy a Git branch or revision expectation")
        if allow_repository_root_ancestor and workspace_root is None:
            # The local-project verifier still requires the caller's actual
            # workspace boundary; an inferred Git ancestor is never used.
            pass
        return observed_local

    top_level = _git(resolved_checkout, "rev-parse", "--show-toplevel")
    common = _git(
        resolved_checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    git_directory = _git(
        resolved_checkout, "rev-parse", "--path-format=absolute", "--absolute-git-dir"
    )
    head = _git(resolved_checkout, "rev-parse", "HEAD")
    branch = _git(resolved_checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
    if (
        top_level is None
        or top_level.returncode != 0
        or common is None
        or common.returncode != 0
        or git_directory is None
        or git_directory.returncode != 0
        or head is None
        or head.returncode != 0
        or branch is None
        or branch.returncode not in (0, 1)
    ):
        reject(
            "Git could not establish the checkout, branch, and common-directory identities"
        )
    try:
        observed_top_level = Path(top_level.stdout.strip()).resolve(strict=True)
        raw_common = Path(os.path.abspath(common.stdout.strip()))
        common_directory = raw_common.resolve(strict=True)
        raw_git_directory = Path(os.path.abspath(git_directory.stdout.strip()))
        absolute_git_directory = raw_git_directory.resolve(strict=True)
    except OSError as error:
        reject(f"Git checkout identity could not be resolved: {error}")
    if observed_top_level != resolved_checkout:
        reject("Git top-level path does not match the selected checkout")
    if (
        raw_common != common_directory
        or common_directory.name != ".git"
        or not common_directory.is_dir()
    ):
        reject("Git common directory is not a canonical repository directory")
    if raw_git_directory != absolute_git_directory:
        reject("Git administrative directory traverses a symbolic link")

    repository_root = common_directory.parent
    try:
        if workspace_root is None:
            raw_workspace = repository_root.parent
        else:
            raw_workspace = Path(workspace_root).expanduser()
        absolute_workspace = Path(os.path.abspath(raw_workspace))
        resolved_workspace = absolute_workspace.resolve(strict=True)
    except OSError as error:
        reject(f"authorized workspace root is unavailable: {error}")
    if absolute_workspace != resolved_workspace or not resolved_workspace.is_dir():
        reject("authorized workspace root is not canonical")
    repository_root_ancestor = False
    if repository_root.parent != resolved_workspace:
        if allow_repository_root_ancestor:
            try:
                resolved_workspace.relative_to(repository_root)
                repository_root_ancestor = True
            except ValueError:
                reject(
                    "Git common repository is neither the authorized workspace repository "
                    "nor an ancestor of that workspace"
                )
        else:
            reject("Git common repository is not an immediate repository in the authorized workspace")
    if expected_repository_root is not None:
        try:
            raw_expected_root = Path(expected_repository_root).expanduser()
            absolute_expected_root = Path(os.path.abspath(raw_expected_root))
            resolved_expected_root = absolute_expected_root.resolve(strict=True)
        except OSError as error:
            reject(f"expected repository root is unavailable: {error}")
        if absolute_expected_root != resolved_expected_root or resolved_expected_root != repository_root:
            reject("Git common directory does not match the selected repository root")

    for manifest_root in (repository_root, resolved_checkout):
        manifest_directory = manifest_root / ".mncs"
        manifest_path = manifest_directory / "project.json"
        if manifest_directory.is_symlink() or manifest_path.is_symlink():
            reject("MNCS repository manifest identity cannot traverse a symbolic link")

    actual_repository = repository
    root_manifest = _manifest(repository_root)
    checkout_manifest = _manifest(resolved_checkout)
    if actual_repository is None:
        actual_repository = (
            root_manifest.get("repository") if isinstance(root_manifest, dict) else None
        )
    if (not isinstance(actual_repository, str) or not actual_repository
            or not isinstance(root_manifest, dict)
            or not isinstance(checkout_manifest, dict)
            or root_manifest.get("repository") != actual_repository
            or checkout_manifest.get("repository") != actual_repository):
        reject("Git checkout and repository manifest identities do not match")
    if (not repository_root_ancestor
            and repository_root.parent != resolved_workspace):
        reject("repository manifest identity does not name the selected workspace checkout")

    try:
        relative_checkout = resolved_checkout.relative_to(resolved_workspace)
    except ValueError:
        reject("Git checkout escapes the authorized workspace")
    cursor = resolved_workspace
    for part in relative_checkout.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            reject("Git checkout path traverses a symbolic link")

    registered = []
    worktree_rows = _worktrees(repository_root)
    for row in worktree_rows:
        raw_registered_path = row.get("path")
        if not raw_registered_path:
            continue
        try:
            absolute_registered_path = Path(os.path.abspath(raw_registered_path))
            resolved_registered_path = absolute_registered_path.resolve(strict=False)
        except OSError:
            continue
        direct_match = (
            absolute_registered_path == resolved_registered_path
            and resolved_registered_path == resolved_checkout
        )
        alias_match = (
            resolved_registered_path == resolved_checkout
            and _registered_worktree_alias_matches(
                resolved_checkout,
                repository_root,
                common_directory,
                absolute_git_directory,
                raw_registered_path,
            )
        )
        if direct_match or alias_match:
            registered.append(row)
    if len(registered) != 1 or "prunable" in registered[0]:
        candidates = [
            {
                "path": row.get("path"),
                "branch": row.get("branch"),
                "head": row.get("head"),
                "prunable": row.get("prunable"),
            }
            for row in registered
        ]
        reject(
            "Git checkout is not one unique registered, available worktree",
            registered_worktree_candidates=candidates,
            matching_worktree_count=len(registered),
        )
    registered_head = registered[0].get("head")
    registered_branch = registered[0].get("branch")
    if registered_branch and registered_branch.startswith("refs/heads/"):
        registered_branch = registered_branch[len("refs/heads/"):]
    observed_branch = branch.stdout.strip() if branch.returncode == 0 else None
    observed_head = head.stdout.strip()
    if (registered_head != observed_head
            or registered_branch != observed_branch
            or (expected_branch is not None and expected_branch != (observed_branch or ""))
            or (expected_head is not None and expected_head != observed_head)):
        reject("registered worktree branch or revision does not match the observed checkout")

    identity = repository_checkout_identity(
        resolved_workspace, actual_repository, resolved_checkout
    )
    return {
        "repository": actual_repository,
        "path": str(resolved_checkout),
        "workspace_root": str(resolved_workspace),
        "repository_root": str(repository_root),
        "git_common_directory": str(common_directory),
        "version_control": "git",
        "branch": observed_branch or "",
        "head": observed_head,
        "manifest_identity": digest_hex({
            "repository": actual_repository,
            "schema_version": root_manifest.get("schema_version"),
        }),
        **identity,
    }


@dataclass
class RepoState:
    """Observed facts about one repository checkout."""

    name: str
    path: str
    manifest_repository: str | None
    manifest_revision: int | None
    branch: str | None
    head: str | None
    dirty: bool | None
    dirty_files: list[str] = field(default_factory=list)
    dirty_truncated: bool = False
    untracked_count: int = 0
    worktrees: list[dict[str, str]] = field(default_factory=list)
    worktree_of: str | None = None
    git_error: str | None = None
    version_control: str = "git"
    project_identity: str | None = None
    content_digest: str | None = None
    content_file_count: int | None = None
    content_byte_count: int | None = None
    content_entry_count: int | None = None
    manifest_identity: str | None = None

    def record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "worktree_of": self.worktree_of,
            "manifest_repository": self.manifest_repository,
            "manifest_revision": self.manifest_revision,
            "branch": self.branch,
            "head": self.head,
            "dirty": self.dirty,
            "dirty_files": self.dirty_files,
            "dirty_truncated": self.dirty_truncated,
            "untracked_count": self.untracked_count,
            "worktrees": self.worktrees,
            "git_error": self.git_error,
            "version_control": self.version_control,
            "project_identity": self.project_identity,
            "content_digest": self.content_digest,
            "content_file_count": self.content_file_count,
            "content_byte_count": self.content_byte_count,
            "content_entry_count": self.content_entry_count,
            "manifest_identity": self.manifest_identity,
        }


def inspect_repo(path: Path, *, deadline: float | None = None,
                 _refresh: bool = False,
                 _worktree_inventory: list[dict[str, str]] | None = None) -> RepoState | None:
    """Inspect one directory; return None when it is not a git checkout."""
    try:
        key = str(Path(path).resolve())
    except OSError:
        return None
    has_git_marker = (path / ".git").exists() or (path / ".git").is_symlink()
    local_registration = (
        None if has_git_marker else local_project_registration(path)
    )
    if not _refresh and local_registration is None and key in _inspect_cache:
        cached = _inspect_cache[key]
        return (replace(cached, worktrees=_worktree_inventory)
                if cached is not None and _worktree_inventory is not None else cached)
    if not has_git_marker:
        if local_registration is None:
            _inspect_cache[key] = None
            return None
        tree = local_project_tree_facts(path)
        state = RepoState(
            name=path.name,
            path=str(Path(path).resolve()),
            manifest_repository=local_registration["repository"],
            manifest_revision=None,
            branch=None,
            head=None,
            dirty=None,
            dirty_files=[],
            dirty_truncated=False,
            untracked_count=0,
            worktrees=[],
            git_error=None,
            version_control="none",
            project_identity=local_registration["identity"],
            content_digest=tree["content_digest"],
            content_file_count=tree["content_file_count"],
            content_byte_count=tree["content_byte_count"],
            content_entry_count=tree["content_entry_count"],
            manifest_identity=digest_hex({
                "kind": LOCAL_PROJECT_REGISTRATION_KIND,
                "repository": local_registration["repository"],
                "project_identity": local_registration["identity"],
            }),
        )
        _inspect_cache[key] = state
        return state
    manifest = _manifest(path)
    head_proc = _git(path, "rev-parse", "HEAD", deadline=deadline)
    head = head_proc.stdout.strip() if head_proc and head_proc.returncode == 0 else None
    branch_proc = _git(path, "branch", "--show-current", deadline=deadline)
    branch = branch_proc.stdout.strip() if branch_proc and branch_proc.returncode == 0 else None
    if branch_proc is None:
        git_error: str | None = "git unavailable or timed out"
    elif head is None:
        git_error = "head unresolvable"
    else:
        git_error = None
    lines, truncated = _porcelain(path, deadline=deadline)
    untracked = sum(1 for line in lines if line.startswith("??"))
    state = RepoState(
        name=path.name,
        path=str(path),
        manifest_repository=manifest.get("repository") if manifest else None,
        manifest_revision=manifest.get("revision") if manifest else None,
        branch=branch or None,
        head=head,
        dirty=bool(lines),
        dirty_files=lines,
        dirty_truncated=truncated,
        untracked_count=untracked,
        worktrees=(_worktree_inventory if _worktree_inventory is not None
                   else _worktrees(path, deadline=deadline)),
        git_error=git_error,
        version_control="git",
    )
    # Transient git failures (timeouts) are never cached: a loaded moment
    # must not become a permanent "unavailable" verdict for the process.
    if git_error is None:
        _inspect_cache[key] = state
    return state


def repository_checkout_identity(
    workspace_root: str | Path,
    repository: str,
    checkout: str | Path,
) -> dict[str, str]:
    """Return stable identity facts for one checkout within a workspace.

    The relative checkout and Git common-directory identities distinguish
    linked worktrees while the remote digest helps retain identity when the
    workspace is observed through a different mount namespace.
    """
    root = Path(workspace_root).resolve()
    resolved = Path(checkout).resolve(strict=True)
    observed_path = resolved.relative_to(root).as_posix()
    if not (resolved / ".git").exists() and not (resolved / ".git").is_symlink():
        registration = local_project_registration(resolved)
        if registration is None or registration["repository"] != repository:
            raise WorkspaceResolutionError(
                "local project identity does not match the selected repository",
                diagnostics={"code": "local-project-identity-mismatch",
                             "path": str(resolved), "repository": repository},
            )
        common_identity = local_project_resource(repository, registration["identity"])
        return {
            "checkout_identity": "local-checkout:" + digest_hex({
                "repository": repository,
                "project_identity": registration["identity"],
                "observed_path": observed_path,
            }),
            "git_common_directory_identity": common_identity,
            "observed_path": observed_path,
        }
    common = _git(
        resolved, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    remote = _git(resolved, "config", "--get", "remote.origin.url")
    common_material: dict[str, Any] = {"repository": repository}
    if common is not None and common.returncode == 0:
        common_path = Path(common.stdout.strip()).resolve()
        try:
            common_relative = common_path.relative_to(root).as_posix()
        except ValueError:
            common_relative = None
        if common_relative is not None:
            common_material["common_directory"] = common_relative
    if remote is not None and remote.returncode == 0 and remote.stdout.strip():
        common_material["remote_identity"] = digest_hex(remote.stdout.strip())
    common_identity = "git-common:" + digest_hex(common_material)
    checkout_identity = "checkout:" + digest_hex({
        "repository": repository,
        "path": observed_path,
        "git_common_directory_identity": common_identity,
    })
    return {
        "checkout_identity": checkout_identity,
        "git_common_directory_identity": common_identity,
        "observed_path": observed_path,
    }


MANAGED_WORKTREES_DIR = ".worktrees"


def _filtered_porcelain_names(lines: list[str]) -> list[str]:
    """Drop managed-worktree control-plane paths from porcelain lines."""
    return [line for line in lines
            if line[3:] != MANAGED_WORKTREES_DIR and
            not line[3:].startswith(MANAGED_WORKTREES_DIR + "/")]


def quick_repo_facts(path: Path, *, _refresh: bool = False) -> dict[str, Any] | None:
    """Cheap exact change-detection facts for one checkout.

    Three bounded git calls (head+branch, tracked status, untracked list)
    capture exactly the facts a full scan would compare for staleness:
    revision, branch, and the complete dirty/untracked content digests.
    Control-plane `.worktrees/` paths are excluded exactly like the full
    scan. Returns None when the checkout is not git-readable; callers must
    treat None as changed (invalidate), never as clean.
    """
    import hashlib

    repo = Path(path)
    try:
        key = str(repo.resolve())
    except OSError:
        return None
    local_project = (
        not (repo / ".git").exists() and not (repo / ".git").is_symlink()
        and local_project_registration(repo) is not None
    )
    if not _refresh and not local_project and key in _quick_cache:
        return _quick_cache[key]
    if not repo.is_dir():
        return None
    if not (repo / ".git").exists() and not (repo / ".git").is_symlink():
        registration = local_project_registration(repo)
        if registration is None:
            return None
        try:
            tree = local_project_tree_facts(repo)
        except WorkspaceResolutionError:
            return None
        facts = {"version_control": "none",
                 "project_identity": registration["identity"],
                 "content_digest": tree["content_digest"],
                 "content_file_count": tree["content_file_count"],
                 "content_byte_count": tree["content_byte_count"],
                 "dirty": None, "head": None, "branch": None}
        _quick_cache[key] = facts
        return facts
    identity = _git(repo, "rev-parse", "HEAD", "--abbrev-ref", "HEAD")
    if identity is None or identity.returncode != 0:
        return None
    lines = identity.stdout.splitlines()
    if len(lines) < 2 or not lines[0].strip():
        return None
    branch = lines[1].strip()
    if branch == "HEAD":
        # Detached head: match `branch --show-current` (empty) semantics.
        branch = ""
    tracked = _git(repo, "status", "--porcelain=v1", "--untracked-files=no")
    if tracked is None or tracked.returncode != 0:
        return None
    others = _git(repo, "ls-files", "--others", "--exclude-standard")
    if others is None or others.returncode != 0:
        return None
    tracked_lines = _filtered_porcelain_names(
        [line for line in tracked.stdout.splitlines() if line.strip()])
    untracked_lines = sorted(
        line for line in (entry.strip() for entry in others.stdout.splitlines())
        if line and line != MANAGED_WORKTREES_DIR
        and not line.startswith(MANAGED_WORKTREES_DIR + "/"))
    tracked_digest = hashlib.sha256("\n".join(tracked_lines).encode()).hexdigest()
    untracked_digest = hashlib.sha256("\n".join(untracked_lines).encode()).hexdigest()
    facts = {"head": lines[0].strip(), "branch": branch or None,
             "dirty": bool(tracked_lines) or bool(untracked_lines),
             "tracked_digest": tracked_digest, "untracked_digest": untracked_digest}
    _quick_cache[key] = facts
    return facts


def manifest_content_digest(path: Path) -> dict[str, str | None]:
    """Content hashes for every declaration file discovery reads in a repo."""
    import hashlib

    repo = Path(path)
    files = [".mncs/project.json", "family-semantic-contracts-v1.json"]
    inventory = _obligation_inventory_name(repo)
    if inventory is not None:
        files.append(inventory)
    digests: dict[str, str | None] = {}
    for name in files:
        try:
            raw = (repo / name).read_bytes()
        except OSError:
            digests[name] = None
        else:
            digests[name] = hashlib.sha256(raw).hexdigest()
    return digests


def _obligation_inventory_name(repo: Path) -> str | None:
    """Resolve the verification obligation inventory path (mirrors discovery)."""
    try:
        manifest = json.loads((repo / ".mncs" / "project.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    verification = manifest.get("verification")
    name = verification.get("obligation_inventory") if isinstance(verification, dict) else None
    if not isinstance(name, str) or not name:
        return None
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return name


def managed_worktree_names(repo: Path) -> list[str] | None:
    """Sorted managed-checkout names, or None when the listing is unreadable."""
    try:
        return sorted(path.name for path in (Path(repo) / MANAGED_WORKTREES_DIR).iterdir()
                      if path.is_dir() and not path.is_symlink())
    except OSError:
        return None


def top_level_checkout_names(base: Path) -> list[str] | None:
    """Immediate Git checkouts or explicitly registered local projects."""
    try:
        return sorted(path.name for path in Path(base).iterdir()
                      if path.is_dir() and not path.is_symlink()
                      and ((path / ".git").exists()
                           or local_project_registration(path) is not None))
    except OSError:
        return None


def _candidate_directories(base: Path) -> list[Path]:
    try:
        return sorted(
            path for path in base.iterdir()
            if path.is_dir() and not path.is_symlink()
            # A workspace-level worktree container is infrastructure, not a
            # repository candidate. Discovery already skips it by name; keep
            # it out of the candidate budget as well so it cannot make an
            # otherwise bounded campaign root fail validation.
            and path.name != MANAGED_WORKTREES_DIR
        )
    except OSError as error:
        raise WorkspaceResolutionError(
            f"workspace root is unreadable: {base} ({error})",
            diagnostics={"code": "workspace-unreadable", "root": str(base)},
        ) from error


def _campaign_definition(definition: dict[str, Any] | None) -> bool:
    if not isinstance(definition, dict):
        return False
    scope = definition.get("workspace_scope")
    return bool(
        isinstance(definition.get("workspace_provider"), dict)
        or isinstance(definition.get("managed_checkouts"), list)
        or (isinstance(scope, dict) and scope.get("kind") == "campaign")
        or definition.get("name") == "mncs-compiler-campaign"
    )


def _root_limit(definition: dict[str, Any] | None) -> int:
    default = 32 if _campaign_definition(definition) else MAX_ROOT_DIRECTORIES
    scope = definition.get("workspace_scope") if isinstance(definition, dict) else None
    requested = scope.get("max_directories") if isinstance(scope, dict) else None
    if isinstance(requested, int) and requested > 0:
        default = requested
    return max(1, min(default, MAX_ROOT_DIRECTORIES))


def repository_selection(definition: dict[str, Any] | None) -> list[str] | None:
    """Explicit immediate checkouts; selection is intent, not a new registry."""
    scope = definition.get("workspace_scope") if isinstance(definition, dict) else None
    names = scope.get("repositories") if isinstance(scope, dict) else None
    if names is None:
        return None
    if (_campaign_definition(definition) or not isinstance(names, list) or not names
            or len(names) > MAX_ROOT_DIRECTORIES or len(set(str(name) for name in names)) != len(names)
            or any(not isinstance(name, str) or not name or name in (".", "..")
                   or Path(name).name != name or "/" in name or "\\" in name for name in names)):
        raise WorkspaceResolutionError("workspace_scope.repositories must select unique immediate checkouts outside campaign provisioning",
                                       diagnostics={"code": "workspace-selection-invalid"})
    return sorted(names)


def _selected_directories(base: Path, repositories: list[str] | None) -> list[Path]:
    if repositories is None:
        return ([base] if ((base / ".git").exists()
                           or local_project_registration(base) is not None)
                else _candidate_directories(base))
    candidates = []
    for name in repositories:
        candidate = base / name
        if not candidate.exists():
            try:
                directories = []
                for entry in base.iterdir():
                    if entry.is_dir():
                        directories.append(entry)
                    if len(directories) > MAX_CASE_VARIANT_DIRECTORIES:
                        break
            except OSError as error:
                raise WorkspaceResolutionError(
                    f"workspace root is unreadable: {base} ({error})",
                    diagnostics={"code": "workspace-unreadable", "root": str(base)},
                ) from error
            if len(directories) > MAX_CASE_VARIANT_DIRECTORIES:
                raise WorkspaceResolutionError(
                    f"workspace root is too broad for case-insensitive checkout resolution: {base}",
                    diagnostics={
                        "code": "workspace-too-broad",
                        "root": str(base),
                        "candidate_directories": len(directories),
                        "max_candidate_directories": MAX_CASE_VARIANT_DIRECTORIES,
                        "inspected_directories": 0,
                    },
                )
            matches = [
                entry for entry in directories
                if entry.name.casefold() == name.casefold()
                and entry.is_dir() and not entry.is_symlink()
            ]
            if len(matches) != 1:
                if matches:
                    candidate = base / name
                else:
                    identity_matches = [
                        entry for entry in directories
                        if entry.is_dir() and not entry.is_symlink()
                        and (_manifest(entry) or {}).get("repository") == name
                    ]
                    if len(identity_matches) > 1:
                        raise WorkspaceResolutionError(
                            f"repository identity selects multiple immediate workspace directories: {name}",
                            diagnostics={
                                "code": "workspace-identity-ambiguous",
                                "repository": name,
                                "paths": [str(item) for item in identity_matches[:8]],
                                "matches": len(identity_matches),
                            },
                        )
                    candidate = identity_matches[0] if identity_matches else base / name
            else:
                candidate = matches[0]
                manifest = _manifest(candidate)
                if (manifest is None
                        or manifest.get("repository") != name):
                    candidate = base / name
        candidates.append(candidate)
    for candidate in candidates:
        if (candidate.is_symlink() or not candidate.is_dir()
                or not ((candidate / ".git").exists()
                        or local_project_registration(candidate) is not None)):
            raise WorkspaceResolutionError(f"selected checkout is missing, a symbolic link, or not a registered project: {candidate}",
                                           diagnostics={"code": "workspace-selected-checkout-unavailable", "path": str(candidate),
                                                        "next": "restore the selected checkout or add an explicit non-Git Environment registration"})
    local_identities: dict[str, Path] = {}
    local_repositories: dict[str, Path] = {}
    for candidate in candidates:
        if (candidate / ".git").exists() or (candidate / ".git").is_symlink():
            continue
        registration = local_project_registration(candidate)
        if registration is None:
            continue
        project_identity = registration["identity"]
        repository = registration["repository"]
        previous = local_identities.get(project_identity) or local_repositories.get(repository)
        if previous is not None and previous != candidate:
            raise WorkspaceResolutionError(
                "selected local projects have conflicting registration identities",
                diagnostics={"code": "workspace-local-project-identity-conflict",
                             "project_identity": project_identity,
                             "repository": repository,
                             "paths": [str(previous), str(candidate)]},
            )
        local_identities[project_identity] = candidate
        local_repositories[repository] = candidate
    return candidates


def validate_workspace_root(
    root: Path | str,
    *,
    definition: dict[str, Any] | None = None,
) -> Path:
    """Validate a root before any Git or provider discovery begins.

    A workspace is an explicit boundary, not a family-wide search hint. The
    cheap directory count prevents an accidental Projects-level root from
    launching dozens of Git status/worktree probes.
    """
    raw = Path(root).expanduser()
    if raw.is_symlink():
        raise WorkspaceResolutionError(
            f"workspace root must not be a symbolic link: {raw}",
            diagnostics={"code": "workspace-symlink", "root": str(raw)},
        )
    base = raw.resolve()
    if not base.exists():
        raise WorkspaceResolutionError(
            f"workspace root does not exist: {base}; pass --workspace to an existing campaign root",
            diagnostics={"code": "workspace-missing", "root": str(base)},
        )
    if not base.is_dir():
        raise WorkspaceResolutionError(
            f"workspace root is not a directory: {base}; pass --workspace to a campaign root",
            diagnostics={"code": "workspace-not-directory", "root": str(base)},
        )

    candidates = _selected_directories(base, repository_selection(definition))
    limit = _root_limit(definition)
    if len(candidates) > limit:
        campaign_note = (
            " Compiler campaigns must use their isolated campaign root; do not use the "
            "Projects directory."
            if _campaign_definition(definition) else ""
        )
        raise WorkspaceResolutionError(
            f"workspace root is too broad: {base} contains {len(candidates)} immediate "
            f"directories (safe limit {limit}). Pass --workspace to a campaign-scoped "
            f"root containing only the selected repositories.{campaign_note}",
            diagnostics={
                "code": "workspace-too-broad",
                "root": str(base),
                "candidate_directories": len(candidates),
                "max_candidate_directories": limit,
                "inspected_directories": 0,
                "next": "pass --workspace to the isolated campaign root",
            },
        )

    provider = definition.get("workspace_provider") if isinstance(definition, dict) else None
    if isinstance(provider, dict):
        repository = str(provider.get("repository", ""))
        checkout = str(provider.get("checkout", ""))
        relative = Path(checkout)
        if not repository or not checkout or relative.is_absolute() or ".." in relative.parts:
            raise WorkspaceResolutionError(
                "workspace provider checkout must be a repository-relative path",
                diagnostics={"code": "workspace-provider-invalid", "root": str(base)},
            )
        checkout_path = base / repository / relative
        if checkout_path.is_symlink() or not checkout_path.is_dir():
            raise WorkspaceResolutionError(
                f"campaign root does not contain the declared workspace provider checkout: "
                f"{checkout_path}; pass --workspace to the campaign root that contains it",
                diagnostics={
                    "code": "workspace-provider-missing",
                    "root": str(base),
                    "provider_repository": repository,
                    "provider_checkout": str(relative),
                },
            )

    return base


def discover_workspace(
    root: Path | str,
    *,
    timeout_seconds: float = WORKSPACE_SCAN_TIMEOUT_SECONDS,
    repositories: list[str] | None = None,
) -> dict[str, Any]:
    """Discover repository checkouts directly under root (non-recursive).

    Managed worktrees at ``<repo>/.worktrees/<name>`` surface as
    first-class records named ``<repo>@<name>`` with ``worktree_of``
    set, so sessions can see and claim them without a family rescan.
    Worktrees stay nested inside their project so sandbox project scope
    remains writable.
    """
    started = time.monotonic()
    base = Path(root).expanduser().resolve()
    try:
        candidates = _selected_directories(base, repositories)
    except WorkspaceResolutionError as error:
        return {
            "root": str(base),
            "error": str(error),
            "repositories": [],
            "repository_count": 0,
            "non_repository_count": 0,
            "scan": {
                "status": "invalid",
                "candidate_directories": 0,
                "inspected_directories": 0,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                "message": str(error),
            },
        }
    except OSError as error:
        return {"root": str(base), "error": str(error), "repositories": []}

    deadline = started + max(0.1, float(timeout_seconds))
    repos: list[dict[str, Any]] = []
    skipped = 0
    inspected = 0
    status = "complete"
    reason = "all immediate directories inspected"
    for candidate in candidates[:MAX_REPOS]:
        if time.monotonic() >= deadline:
            status = "timed_out"
            reason = "workspace scan exceeded its bounded time budget"
            break
        state = inspect_repo(candidate, deadline=deadline)
        inspected += 1
        if state is None:
            if candidate.name != MANAGED_WORKTREES_DIR:
                skipped += 1
            continue
        repos.append(state.record())
        for record in _managed_worktrees(candidate, deadline=deadline,
                                         inventory=state.worktrees):
            repos.append(record)
        if time.monotonic() >= deadline and inspected < len(candidates):
            status = "timed_out"
            reason = "workspace scan exceeded its bounded time budget"
            break
    if inspected < len(candidates) and status == "complete":
        status = "bounded"
        reason = f"workspace scan capped at {MAX_REPOS} directories"
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    scan = {
        "status": status,
        "candidate_directories": len(candidates),
        "inspected_directories": inspected,
        "elapsed_ms": elapsed_ms,
        "budget_seconds": max(0.1, float(timeout_seconds)),
        "message": (
            f"inspected {inspected}/{len(candidates)} immediate directories in "
            f"{elapsed_ms / 1000:.2f}s: {reason}"
        ),
    }
    return {
        "schema_version": "mncs.environment.workspace/1",
        "root": str(base),
        "selection": repositories,
        "repository_count": len(repos),
        "non_repository_count": skipped,
        "repositories": repos,
        "scan": scan,
    }


def _inventory_common_directory(checkout: Path) -> Path | None:
    """Read Git's small metadata files to confirm inventory sharing identity.

    This is only an observation reuse guard, never checkout admission. A stale
    registration may name a path that has since become a different clone.
    Unreadable or unfamiliar metadata falls back to that checkout's own Git.
    """
    def text(path: Path) -> str:
        if path.is_symlink():
            raise ValueError("symlinked Git metadata")
        with path.open(encoding="utf-8") as stream:
            value = stream.read(4097)
        if len(value) > 4096:
            raise ValueError("over-bound Git metadata")
        return value.strip()

    try:
        marker = checkout / ".git"
        if marker.is_symlink():
            return None
        if marker.is_dir():
            directory = marker
        else:
            prefix, separator, target = text(marker).partition(":")
            if prefix != "gitdir" or not separator or not target.strip():
                return None
            directory = checkout / target.strip()
        try:
            common = text(directory / "commondir")
        except FileNotFoundError:
            common = "."
        return (directory / common).resolve(strict=True)
    except (OSError, ValueError, UnicodeError):
        return None


def _managed_worktrees(
    repo: Path,
    *,
    deadline: float | None = None,
    inventory: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """First-class records for worktrees nested in one repository."""
    out: list[dict[str, Any]] = []
    directory = repo / MANAGED_WORKTREES_DIR
    try:
        checkouts = sorted(path for path in directory.iterdir()
                           if path.is_dir() and not path.is_symlink())
    except OSError:
        return out
    registered = {item.get("path") for item in inventory or []}
    common_directory = _inventory_common_directory(repo) if inventory else None
    for checkout in checkouts[:MAX_REPOS]:
        if deadline is not None and time.monotonic() >= deadline:
            break
        # Only reuse the inventory for paths Git actually registered in this
        # repository. A directory under .worktrees may be an unrelated clone.
        shared = (inventory if str(checkout) in registered and common_directory is not None
                  and _inventory_common_directory(checkout) == common_directory else None)
        state = inspect_repo(checkout, deadline=deadline,
                             _worktree_inventory=shared)
        if state is None:
            continue
        state.worktree_of = repo.name
        record = state.record()
        record["name"] = f"{repo.name}@{checkout.name}"
        out.append(record)
    return out


def foreign_work_signals(repo: dict[str, Any]) -> list[dict[str, str]]:
    """Heuristics marking work another consumer may own (reasons, not verdicts)."""
    signals: list[dict[str, str]] = []
    branch = repo.get("branch")
    if branch and branch not in MAIN_BRANCHES:
        signals.append({"kind": "foreign-branch", "detail": f"on branch {branch}"})
    if repo.get("dirty"):
        signals.append(
            {"kind": "dirty-tree", "detail": f"{len(repo.get('dirty_files', []))} changed paths"}
        )
    for worktree in repo.get("worktrees", [])[1:]:
        signals.append(
            {
                "kind": "linked-worktree",
                "detail": f"{worktree.get('path')} @ {worktree.get('branch', worktree.get('head', '?'))}",
            }
        )
    if repo.get("git_error"):
        signals.append({"kind": "git-unreadable", "detail": str(repo.get("git_error"))})
    return signals
