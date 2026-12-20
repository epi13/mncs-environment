"""Bounded filesystem/Git observation transport, never domain policy.

Git enumerates a checkout only at bootstrap or after external drift. Normal
observation stats that established catalogue and Git control files. Immutable
catalogues are disposable artifacts bound by a digest in the Store snapshot.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from . import evidence_store
from . import workspace as workspace_module
from .identity import digest_hex
from .persist import write_json
from .store_backend import StoreUnavailable

MAX_PATHS = 30000
CATALOGUE_SCHEMA = "mncs.environment.repository-observation/1"
REPOSITORY_CATALOGUE_OWNER = "repository-observation"
LIBRARY_CATALOGUE_OWNER = "library-observation"
TRANSIENT_OBSERVATION_PARTS = frozenset({".worktrees", "__pycache__", ".pytest_cache"})


def _is_transient_path(name: str) -> bool:
    return any(part in TRANSIENT_OBSERVATION_PARTS for part in Path(name).parts)


def stamp(path: Path):
    try:
        item = path.stat()
        link = path.lstat()
        return [item.st_dev, item.st_ino, item.st_mode, item.st_size,
                item.st_mtime_ns, item.st_ctime_ns, link.st_ino, link.st_ctime_ns]
    except FileNotFoundError:
        return None


def git_directories(checkout: Path) -> tuple[Path, Path]:
    pointer = checkout / ".git"
    if pointer.is_dir():
        directory = pointer
    else:
        value = pointer.read_text().strip()
        if not value.startswith("gitdir: "):
            raise ValueError("invalid Git directory pointer")
        directory = (checkout / value[8:]).resolve()
    common_pointer = directory / "commondir"
    common = (directory / common_pointer.read_text().strip()).resolve() if common_pointer.is_file() else directory
    return directory, common


def control_paths(checkout: Path) -> list[Path]:
    directory, common = git_directories(checkout)
    pointer = checkout / ".git"
    # Git may rewrite its index and touch the containing .git directory when
    # status refreshes stat-cache entries. Source file stamps below already
    # observe the actual worktree change; index bookkeeping is not a provider
    # or repository-control change and must not fan out to every owner.
    result = ([] if pointer.is_dir() else [pointer]) + [
              directory / "HEAD", directory / "commondir",
              common / "packed-refs", common / "config",
              common / "worktrees", common / "refs", common / "refs/heads",
              common / "info/exclude"]
    head = (directory / "HEAD").read_text().strip()
    if head.startswith("ref: "):
        result.append(common / head[5:])
    # Worktree registration affects authority even when selected HEAD is stable.
    if (common / "worktrees").is_dir():
        for worktree in sorted((common / "worktrees").iterdir()):
            result.extend([worktree, worktree / "gitdir", worktree / "HEAD"])
    return result


def _enumerate(checkout: Path) -> list[str]:
    completed = subprocess.run(
        [workspace_module.git_binary(), "-C", str(checkout), "ls-files",
         "--cached", "--others", "--exclude-standard", "-z"], capture_output=True, timeout=10, check=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    paths = sorted({os.fsdecode(value) for value in completed.stdout.split(b"\0") if value})
    paths = [name for name in paths if not _is_transient_path(name)]
    if len(paths) > MAX_PATHS or any(Path(name).is_absolute() or ".." in Path(name).parts for name in paths):
        raise ValueError("repository observation exceeds bounded path contract")
    return paths


def _material(checkout: Path, paths: list[str]) -> dict:
    directories = {"."}
    for name in paths:
        directories.update(str(parent) for parent in Path(name).parents)
    return {"files": {name: stamp(checkout / name) for name in paths},
            "directories": {name: stamp(checkout / name) for name in sorted(directories)},
            "control": {str(path): stamp(path) for path in control_paths(checkout)}}


def _catalogue(session, payload: dict,
               owner: str = REPOSITORY_CATALOGUE_OWNER) -> dict:
    identity = digest_hex(payload, length=64)
    if hasattr(getattr(session, "store", None), "backend"):
        reference = evidence_store.publish(session, owner, payload)
        if reference is None:
            raise StoreUnavailable(
                "Store-backed repository observations require immutable evidence publication",
                code="provider-operation-unsupported",
            )
        return {"identity": identity, "reference": reference,
                "checkout": payload["checkout"]}
    path = session.state_dir / "sessions" / session.session_id / "observation-catalogues" / (identity + ".json")
    try:
        current = json.loads(path.read_text())
    except (OSError, ValueError):
        current = None
    if current != payload:
        write_json(path, payload)
    return {"identity": identity, "artifact": str(path), "checkout": payload["checkout"]}


def _load_catalogue(session, prior: dict, owner: str, expected_directory: Path) -> dict:
    reference = prior.get("reference")
    if evidence_store.is_store_reference(reference):
        return evidence_store.read(session, owner, reference)
    # Older Store snapshots retained derived catalogues as file-side caches.
    # Read them only for migration; every changed/new catalogue is published
    # through Store below. File-debug sessions continue to use their explicit
    # local projection.
    artifact = prior.get("artifact")
    if not isinstance(artifact, str):
        raise TypeError("observation catalogue has no durable reference")
    path = Path(artifact)
    if not path.resolve().is_relative_to(expected_directory.resolve()):
        raise ValueError("observation catalogue escapes session artifacts")
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise TypeError("observation catalogue is not an object")
    return value


def _selected_checkout_record(session, checkout: Path) -> dict | None:
    snapshot = getattr(session, "snapshot", None)
    if not isinstance(snapshot, dict):
        return None
    workspace = snapshot.get("workspace")
    workspace_root_value = workspace.get("root") if isinstance(workspace, dict) else None
    workspace_root = (Path(workspace_root_value)
                      if isinstance(workspace_root_value, str) else None)
    selected = snapshot.get("selected_checkouts")
    if not isinstance(selected, dict):
        return None
    for record in selected.values():
        if not isinstance(record, dict) or not isinstance(record.get("path"), str):
            continue
        path = Path(record["path"])
        if not path.is_absolute() and workspace_root is not None:
            path = workspace_root / path
        if path.resolve() == checkout:
            return record
    return None


def _prior_is_local_project(session, prior: dict | None) -> bool:
    if not isinstance(prior, dict):
        return False
    expected = session.state_dir / "sessions" / session.session_id / "observation-catalogues"
    try:
        old = _load_catalogue(session, prior, REPOSITORY_CATALOGUE_OWNER, expected)
    except (OSError, TypeError, ValueError, KeyError):
        return False
    return old.get("version_control") == "none"


def _observe_local_project(session, checkout: Path,
                           prior: dict | None) -> tuple[dict, list[dict], dict]:
    """Observe one explicitly registered project without inventing Git state.

    The workspace owner already implements the bounded, symlink-safe tree
    identity used by local-project admission and claims. Reuse that identity
    here so ambient change detection has the same content boundary.
    """
    old = None
    if prior:
        expected = session.state_dir / "sessions" / session.session_id / "observation-catalogues"
        old = _load_catalogue(session, prior, REPOSITORY_CATALOGUE_OWNER, expected)
        if (digest_hex(old, length=64) != prior["identity"]
                or old.get("version_control") != "none"
                or not isinstance(old.get("material"), dict)):
            raise ValueError("corrupt or misbound local-project catalogue")

    snapshot = getattr(session, "snapshot", None)
    workspace = snapshot.get("workspace") if isinstance(snapshot, dict) else None
    workspace_root_value = workspace.get("root") if isinstance(workspace, dict) else None
    workspace_root = (Path(workspace_root_value)
                      if isinstance(workspace_root_value, str)
                      else checkout.parent)
    selected_record = _selected_checkout_record(session, checkout)
    previous_material = old.get("material", {}) if old else {}
    expected_identity = previous_material.get("project_identity")
    selected_identity = (selected_record.get("project_identity")
                         if isinstance(selected_record, dict) else None)
    if (isinstance(expected_identity, str)
            and isinstance(selected_identity, str)
            and expected_identity != selected_identity):
        raise ValueError("local-project catalogue conflicts with selected identity")
    if not isinstance(expected_identity, str) and isinstance(selected_identity, str):
        expected_identity = selected_identity
    facts = workspace_module.verify_registered_local_project(
        checkout,
        workspace_root=workspace_root,
        expected_project_identity=(expected_identity
                                   if isinstance(expected_identity, str) else None),
    )
    selected_manifest_identity = (
        selected_record.get("manifest_identity")
        if isinstance(selected_record, dict) else None
    )
    if (isinstance(selected_manifest_identity, str)
            and selected_manifest_identity != facts["manifest_identity"]):
        raise ValueError("local-project manifest identity conflicts with selection")
    material = {
        "version_control": "none",
        "manifest_identity": facts["manifest_identity"],
        "project_identity": facts["project_identity"],
        "checkout_identity": facts["checkout_identity"],
        "content_digest": facts["content_digest"],
        "content_file_count": facts["content_file_count"],
        "content_byte_count": facts["content_byte_count"],
        "content_entry_count": facts["content_entry_count"],
    }
    events = []
    if old and old.get("checkout") != str(checkout):
        events.append({
            "kind": "repository.checkout_changed",
            "project_identity": facts["project_identity"],
            "previous_checkout": old.get("checkout"),
            "checkout": str(checkout),
            "previous_checkout_identity": previous_material.get("checkout_identity"),
            "checkout_identity": facts["checkout_identity"],
        })
    if (old and material.get("content_digest")
            != previous_material.get("content_digest")):
        events.append({
            "kind": "repository.content_changed",
            "checkout": str(checkout),
            "project_identity": facts["project_identity"],
            "previous_content_digest": previous_material.get("content_digest"),
            "content_digest": facts["content_digest"],
        })
    payload = {
        "schema_version": CATALOGUE_SCHEMA,
        "checkout": str(checkout),
        "version_control": "none",
        "material": material,
    }
    catalogue = (
        prior if old and material == previous_material
        else _catalogue(session, payload, REPOSITORY_CATALOGUE_OWNER)
    )
    return catalogue, events, {
        "metadata_paths": facts["content_entry_count"],
        # Local identity is content-addressed, so every pass rehashes the
        # bounded tree instead of trusting timestamps or fabricated revisions.
        "enumerated": True,
    }


def observe_repository(session, checkout: Path, prior: dict | None) -> tuple[dict, list[dict], dict]:
    checkout = checkout.resolve()
    git_marker = checkout / ".git"
    selected = _selected_checkout_record(session, checkout)
    selected_local_project = (
        isinstance(selected, dict) and selected.get("version_control") == "none"
    )
    registered_local_project = (
        not git_marker.exists() and not git_marker.is_symlink()
        and workspace_module.local_project_registration(checkout) is not None
    )
    if not git_marker.exists() and not git_marker.is_symlink() and (
            selected_local_project or registered_local_project
            or _prior_is_local_project(session, prior)):
        return _observe_local_project(session, checkout, prior)
    old = None
    if prior:
        expected = session.state_dir / "sessions" / session.session_id / "observation-catalogues"
        old = _load_catalogue(session, prior, REPOSITORY_CATALOGUE_OWNER, expected)
        if digest_hex(old, length=64) != prior["identity"] or old.get("checkout") != str(checkout):
            raise ValueError("corrupt or misbound repository catalogue")
    enumerated = old is None
    paths = list(old["material"]["files"]) if old else _enumerate(checkout)
    material = _material(checkout, paths)
    events = []
    if old and material != old["material"]:
        previous = old["material"]
        if material["control"] != previous["control"]:
            events.append({"kind": "repository.control_changed", "checkout": str(checkout)})
        if material["directories"] != previous["directories"] or material["control"] != previous["control"]:
            paths = _enumerate(checkout)
            enumerated = True
            material = _material(checkout, paths)
        for name in sorted(set(material["files"]) | set(previous["files"])):
            if _is_transient_path(name):
                continue
            if material["files"].get(name) != previous["files"].get(name):
                events.append({"kind": "file.changed", "checkout": str(checkout), "path": name})
    payload = {"schema_version": CATALOGUE_SCHEMA, "checkout": str(checkout), "material": material}
    # Byte-identical observations produce no file writes and no Store changes.
    return (_catalogue(session, payload, REPOSITORY_CATALOGUE_OWNER)
            if old is None or material != old["material"] else prior,
            events, {"metadata_paths": sum(len(value) for value in material.values()),
                     "enumerated": enumerated})


def observe_artifact(path: Path, prior: dict | None = None) -> dict:
    """Selected artifact bytes; build and execution receipts remain owner facts."""
    current = stamp(path)
    if prior and prior.get("stamp") == current and prior.get("address") == str(path.resolve()):
        return prior
    if current is None or not path.is_file():
        return {"address": str(path.resolve()), "stamp": current, "status": "unavailable"}
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return {"address": str(path.resolve()), "stamp": current,
            "artifact_identity": "sha256:" + digest.hexdigest(),
            "status": "observed", "build_origin": "unknown"}


def observe_library(session, root: Path, prior: dict | None = None) -> dict:
    """Content-bound library inventory with metadata-only warm observation.

    A library can be a provider bundle outside a Git checkout. Filesystem
    enumeration is bootstrap/external-directory-drift work; unchanged files
    reuse exact byte digests, never just a path or repository revision.
    """
    root = root.resolve()
    old = None
    if prior:
        expected = session.state_dir / "sessions" / session.session_id / "observation-catalogues"
        old = _load_catalogue(session, prior, LIBRARY_CATALOGUE_OWNER, expected)
        if digest_hex(old, length=64) != prior["identity"] or old["checkout"] != str(root):
            raise ValueError("corrupt library catalogue")
    material = old.get("material", {}) if old else {}
    directories = material.get("directories", {})
    changed = not old or any(stamp(root / name) != value for name, value in directories.items())
    if changed:
        files, directories = [], {}
        for base, children, names in os.walk(root, followlinks=False):
            children[:] = sorted(name for name in children if name not in (".git", "target", ".mncs"))
            relative = Path(base).relative_to(root)
            directories[str(relative)] = stamp(Path(base))
            files.extend(str(relative / name) for name in names)
            if len(files) + len(directories) > MAX_PATHS:
                raise ValueError("library inventory exceeds bounded path contract")
    else:
        files = list(material["files"])
    artifacts = {name: observe_artifact(root / name, material.get("files", {}).get(name)) for name in sorted(files)}
    payload = {"schema_version": "mncs.environment.library-observation/1", "checkout": str(root),
               "material": {"files": artifacts, "directories": directories}}
    ref = (_catalogue(session, payload, LIBRARY_CATALOGUE_OWNER)
           if not old or payload != old else dict(prior))
    ref["content_identity"] = "sha256:" + digest_hex({name: value.get("artifact_identity") for name, value in artifacts.items()}, length=64)
    return ref
