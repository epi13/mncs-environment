"""Capability discovery, binding, availability, and invocation plumbing.

Discovery is data-driven: repository-owned `family-semantic-contracts-v1.json`
declarations and `.mncs/project.json` manifests become CapabilityBindings.
Only addressing (turning a declared entrypoint spelling into an executable
path) uses a small explicit bootstrap table, recorded as a pressure for
canonical provider addressing. Invocation is transport only: authority is
checked by the session before this module ever spawns a process.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .identity import digest_hex
from .workspace import local_project_registration

SCHEMA = "mncs.environment.capability-binding/1"
DEFAULT_OUTPUT_LIMIT_BYTES = 64 * 1024
MAX_OUTPUT_LIMIT_BYTES = 2 * 1024 * 1024
MAX_SHAREABLE_ARTIFACTS = 64
MAX_SHAREABLE_ARTIFACT_PATH_CHARS = 1024

#: Doctor's projection-health binding, consumed by structure conformance and
#: projection reconciliation. Single spelling; capability renames land here.
DOCTOR_PROJECTION_HEALTH = "mncs-doctor:projection-health"

# Bootstrap addressing for declared entrypoint spellings. Each entry maps a
# known spelling to candidate executables (checked in order). Providers
# should eventually expose canonical addressing; until then this table is
# the explicit, tested seam — not scattered per-caller shell knowledge.
ENTRYPOINT_CANDIDATES: dict[str, list[str]] = {
    "mncs test": ["{language_bin}"],
    "mncs call": ["{language_bin}"],
    "mncs-test": ["{workspace}/mncs-test/bin/mncs-test"],
    "mncs-debug": ["{workspace}/mncs-debug/bin/mncs-debug"],
    "mncs-registry-context": ["{workspace}/mncs-atlas/registry/__main__.py"],
}

# Proven orientation adapter retained until Atlas publishes its invocation.
# This is an explicit provider contract, never inferred from fingerprint files.
MANIFEST_BOOTSTRAP_INVOCATIONS = {
    ("mncs-atlas", "context-capsule"): {"kind": "python", "path": "registry/__main__.py"},
}


class CapabilityError(ValueError):
    """Raised for unusable capability declarations or invocations."""


SESSION_ID_ARG = "{session_id}"


def bind_session_context(
    binding: dict[str, Any], argv: list[str], *, session_id: str,
) -> dict[str, Any]:
    """Resolve an exact session argument in a fixed invocation contract.

    Session-bound invocations pin their target to the already-authorized
    Environment session and accept no caller-supplied arguments. This keeps a
    capability from turning a session identity supplied by its caller into a
    cross-session read selector.
    """
    fixed_argv = binding.get("fixed_argv", [])
    if not isinstance(fixed_argv, list):
        raise CapabilityError("fixed_argv must be a list")
    marked = [item for item in fixed_argv
              if isinstance(item, str) and SESSION_ID_ARG in item]
    if not marked:
        return binding
    if marked != [SESSION_ID_ARG]:
        raise CapabilityError(
            f"{SESSION_ID_ARG} must occupy one complete fixed_argv item"
        )
    if not session_id:
        raise CapabilityError("session-bound invocation requires an Environment session")
    if argv:
        raise CapabilityError("session-bound invocation accepts no caller arguments")
    resolved = dict(binding)
    resolved["fixed_argv"] = [
        session_id if item == SESSION_ID_ARG else item for item in fixed_argv
    ]
    return resolved


def validate_output_limit_bytes(value: int) -> int:
    """Validate an explicit, bounded capability-output capture window."""
    if type(value) is not int or value < 1 or value > MAX_OUTPUT_LIMIT_BYTES:
        raise CapabilityError(
            f"output_limit_bytes must be an integer between 1 and {MAX_OUTPUT_LIMIT_BYTES}"
        )
    return value


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def resolve_executable(candidates: list[str]) -> str | None:
    for candidate in candidates:
        if "/" in candidate:
            if Path(candidate).is_file():
                return candidate
        elif resolved := shutil.which(candidate):
            return resolved
    return None


def _binding_id(provider: str, capability: str, contract_revision: str) -> str:
    return "cap_" + digest_hex(
        {"kind": "capability-binding", "provider": provider, "capability": capability,
         "revision": contract_revision}
    )


def bind(
    *,
    provider: str,
    capability: str,
    contract_revision: str,
    entrypoint: str,
    address: str | None,
    effects: list[str] | None = None,
    shareable_artifacts: list[str] | None = None,
    event_types: list[str] | None = None,
    provenance: dict[str, Any] | None = None,
    provider_root: str | None = None,
    toolchain_address: str | None = None,
    toolchain_env: str | None = None,
    fixed_argv: list[str] | None = None,
    fixed_env: dict[str, str] | None = None,
    timeout_seconds: int | None = None,
    working_directory: str | None = None,
    output_limit_bytes: int | None = None,
    requires_git: bool = False,
) -> dict[str, Any]:
    """Construct a binding record (availability is observed separately)."""
    record = {
        "schema_version": SCHEMA,
        "binding_id": _binding_id(provider, capability, contract_revision),
        "provider": provider,
        "provider_root": provider_root,
        "capability": capability,
        "contract_revision": contract_revision,
        "entrypoint": entrypoint,
        "address": address,
        "toolchain_address": toolchain_address,
        "toolchain_env": toolchain_env,
        "fixed_argv": list(fixed_argv or []),
        "fixed_env": dict(fixed_env or {}),
        "timeout_seconds": timeout_seconds,
        "working_directory": working_directory,
        "effects": list(effects or ["read"]),
        "requires_git": bool(requires_git),
        "applicability": {"status": "unresolved",
                          "reason": "provider checkout context has not been bound"},
        "shareable_artifacts": list(shareable_artifacts or []),
        "event_types": list(event_types if event_types is not None else ["unknown"]),
        "availability": {"status": "unknown", "reason": "not yet probed", "observed_at": None},
        "provenance": provenance or {},
    }
    if output_limit_bytes is not None:
        record["output_limit_bytes"] = validate_output_limit_bytes(
            output_limit_bytes
        )
    return record


def _validated_shareable_artifacts(value: Any) -> list[str] | None:
    """Validate exact relative artifact paths exposed through Store reads."""
    if (not isinstance(value, list) or len(value) > MAX_SHAREABLE_ARTIFACTS):
        return None
    paths: list[str] = []
    for item in value:
        if (not isinstance(item, str)
                or not item
                or len(item) > MAX_SHAREABLE_ARTIFACT_PATH_CHARS
                or "\\" in item
                or "\x00" in item):
            return None
        segments = item.split("/")
        if any(
            segment in {".", ".."}
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", segment)
            for segment in segments
        ):
            return None
        paths.append(item)
    return paths if len(set(paths)) == len(paths) else None


_PROTECTED_TOOLCHAIN_ENV = {
    "PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES", "PYTHONHOME", "PYTHONSTARTUP",
    "PYTHONINSPECT", "BASH_ENV", "ENV",
}


def _selected_repository_toolchain(
    toolchain: Any,
    workspace: Path,
    repository_roots: dict[str, Path] | None,
) -> str | None:
    """Resolve a repository toolchain only from the active checkout closure."""
    if not isinstance(toolchain, dict):
        return None
    repository = toolchain.get("repository")
    relative_raw = toolchain.get("path", ".")
    if not isinstance(repository, str) or not repository:
        return None
    if not isinstance(relative_raw, str) or not relative_raw:
        return None
    relative = Path(relative_raw)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    base = (repository_roots or {}).get(repository)
    if base is None:
        if repository_roots is not None:
            return None
        base = workspace / repository
    base = Path(base).resolve()
    candidate = (base / relative).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return str(candidate) if candidate.exists() else None


def _repository_toolchain_resolution_issue(
    toolchain: Any,
    workspace: Path,
    repository_roots: dict[str, Path] | None,
    *,
    environment_name: str | None = None,
) -> dict[str, Any] | None:
    """Describe a declared repository input that the selected closure lacks."""
    if not isinstance(toolchain, dict):
        return None
    repository = toolchain.get("repository")
    relative_raw = toolchain.get("path", ".")
    if (not isinstance(repository, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", repository) is None
            or repository in {".", ".."}
            or not isinstance(relative_raw, str) or not relative_raw):
        return None
    relative = Path(relative_raw)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    dependency = {"repository": repository, "path": relative.as_posix()}
    scope = (
        "selected-checkout-closure"
        if repository_roots is not None else "workspace-repository"
    )
    code: str | None = None
    if repository_roots is not None:
        base_value = repository_roots.get(repository)
        if base_value is None:
            code = "repository-checkout-not-selected"
            base = None
        else:
            base = Path(base_value).resolve()
    else:
        base = (workspace / repository).resolve()
    if code is None and base is not None:
        if not base.is_dir():
            code = "repository-checkout-not-present"
        else:
            candidate = (base / relative).resolve()
            try:
                candidate.relative_to(base)
            except ValueError:
                code = "dependency-path-escapes-checkout"
            else:
                if not candidate.exists():
                    code = "dependency-path-not-present"
    if code is None:
        return None
    issue: dict[str, Any] = {
        "schema_version": "mncs.environment.invocation-resolution-issue/1",
        "code": code,
        "dependency": dependency,
        "resolution_scope": scope,
        "status": "unresolved",
    }
    if (isinstance(environment_name, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]*", environment_name)):
        issue["environment_name"] = environment_name
    return issue


def _validated_invocation_resolution_issue(value: Any) -> dict[str, Any] | None:
    """Accept only bounded, relative dependency context for public evidence."""
    if not isinstance(value, dict) or value.get("schema_version") != (
        "mncs.environment.invocation-resolution-issue/1"
    ) or value.get("status") != "unresolved":
        return None
    codes = {
        "repository-checkout-not-selected",
        "repository-checkout-not-present",
        "dependency-path-not-present",
        "dependency-path-escapes-checkout",
    }
    scopes = {"selected-checkout-closure", "workspace-repository"}
    code = value.get("code")
    scope = value.get("resolution_scope")
    dependency = value.get("dependency")
    if code not in codes or scope not in scopes or not isinstance(dependency, dict):
        return None
    repository = dependency.get("repository")
    path = dependency.get("path")
    if (not isinstance(repository, str)
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", repository) is None
            or not isinstance(path, str) or len(path) > 256):
        return None
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        return None
    result: dict[str, Any] = {
        "schema_version": "mncs.environment.invocation-resolution-issue/1",
        "code": code,
        "dependency": {"repository": repository, "path": relative.as_posix()},
        "resolution_scope": scope,
        "status": "unresolved",
    }
    environment_name = value.get("environment_name")
    if (isinstance(environment_name, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]*", environment_name)):
        result["environment_name"] = environment_name
    return result


def declared_repository_toolchain_references(
    repository_roots: dict[str, Path | str],
) -> dict[str, list[dict[str, str]]]:
    """Read exact repository dependencies from selected provider declarations.

    These dependencies are execution inputs, not provider checkouts or write
    scopes. Only toolchains in an authenticated selected provider's declared
    ``contracts.provides`` or ``contracts.tests`` entries are considered.
    Fingerprint sources and ambient workspace contents never select a root.
    """
    references: dict[str, list[dict[str, str]]] = {}

    def add(selection: Any, *, provider: str, operation: str) -> None:
        if not isinstance(selection, dict):
            return
        repository = selection.get("repository")
        relative_raw = selection.get("path", ".")
        if (not isinstance(repository, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", repository)
                or repository in {".", ".."}
                or not isinstance(relative_raw, str) or not relative_raw):
            return
        relative = Path(relative_raw)
        if relative.is_absolute() or ".." in relative.parts:
            return
        row = {"provider": provider, "operation": operation,
               "path": relative.as_posix()}
        bucket = references.setdefault(repository, [])
        if row not in bucket:
            bucket.append(row)

    def add_invocation(invocation: Any, *, provider: str, operation: str) -> None:
        if not isinstance(invocation, dict):
            return
        add(invocation.get("toolchain"), provider=provider, operation=operation)
        toolchains = invocation.get("toolchains", {})
        if isinstance(toolchains, dict):
            for variable, selection in sorted(toolchains.items()):
                add(selection, provider=provider,
                    operation=f"{operation}:toolchain:{variable}")

    for provider, raw_root in sorted(repository_roots.items()):
        root = Path(raw_root)
        if root.is_symlink() or not root.is_dir():
            continue
        manifest_path = root / ".mncs" / "project.json"
        try:
            raw = manifest_path.read_bytes()
            if len(raw) > 4 * 1024 * 1024:
                continue
            manifest = json.loads(raw)
        except (OSError, ValueError):
            continue
        if (not isinstance(manifest, dict)
                or manifest.get("repository") != provider):
            continue
        contracts = manifest.get("contracts", {})
        if not isinstance(contracts, dict):
            continue
        provides = contracts.get("provides", [])
        if isinstance(provides, list):
            for entry in provides:
                if isinstance(entry, dict):
                    contract = entry.get("contract")
                    if isinstance(contract, str) and contract:
                        add_invocation(entry.get("invocation"), provider=provider,
                                       operation=f"provide:{contract}")
        tests = contracts.get("tests", [])
        if isinstance(tests, list):
            for entry in tests:
                if not isinstance(entry, dict):
                    continue
                identity = entry.get("test")
                command = entry.get("command")
                if isinstance(identity, str) and identity and isinstance(command, dict):
                    add_invocation(command, provider=provider,
                                   operation=f"test:{identity}")
        semantic_path = root / "family-semantic-contracts-v1.json"
        try:
            semantic_raw = semantic_path.read_bytes()
            semantic = (
                json.loads(semantic_raw)
                if len(semantic_raw) <= 4 * 1024 * 1024 else None
            )
        except (OSError, ValueError):
            semantic = None
        if (isinstance(semantic, dict)
                and semantic.get("repository_id", root.name) == provider):
            semantic_provides = semantic.get("provides", [])
            if isinstance(semantic_provides, list):
                for entry in semantic_provides:
                    if not isinstance(entry, dict):
                        continue
                    contract = entry.get("contract_identity")
                    if isinstance(contract, str) and contract:
                        add_invocation(
                            entry.get("invocation"), provider=provider,
                            operation=f"semantic:{contract}",
                        )
    return {repository: sorted(rows, key=lambda row: (row["provider"], row["operation"], row["path"]))
            for repository, rows in sorted(references.items())}


def descriptor_invocation(
    entry: dict[str, Any],
    repo: Path,
    workspace: Path,
    repository_roots: dict[str, Path] | None = None,
) -> dict[str, Any]:
    """Resolve a provider-declared ``invocation`` block, if usable.

    Returns ``{"address", "toolchain_address", "toolchain_env",
    "fixed_argv", "adapter_library_paths",
    ``timeout_seconds``, ``addressing", ``detail"``, and an optional
    structured ``resolution_issue``. ``addressing`` is ``"descriptor"`` when the
    entry carries a usable declaration, else ``"none"`` with ``detail``
    naming the failure so availability can distinguish a missing
    declaration from an unresolvable one. Paths in ``path``
    are repo-relative; ``toolchain`` can be a workspace-relative file path
    or ``{"repository": id, "path": relative_path}`` to bind a file or
    checkout directory from the selected repository closure. It is exported
    under ``toolchain_env`` (default ``MNCS``) at invoke time. Anything
    unparsable or missing resolves to ``"none"`` -- never a guess.

    The optional ``adapter_library_paths`` field names repo-relative
    directories the provider adapter itself contributes to MNCS library
    resolution beyond obligation-declared roots (for example the test
    runner's private native root). Entries that are not contained
    directories are dropped; a malformed field never breaks addressing.
    """
    empty = {"address": None, "toolchain_address": None,
             "toolchain_env": None, "fixed_argv": [],
             "adapter_library_paths": [], "fixed_env": {}, "timeout_seconds": None,
             "addressing": "none",
             "detail": None}

    def unusable(detail, resolution_issue=None):
        result = dict(empty, detail=detail)
        validated_issue = _validated_invocation_resolution_issue(
            resolution_issue,
        )
        if validated_issue is not None:
            result["resolution_issue"] = validated_issue
        return result

    spec = entry.get("invocation")
    if not isinstance(spec, dict):
        return empty
    fixed_argv = spec.get("fixed_argv", [])
    if not isinstance(fixed_argv, list) or any(
        not isinstance(argument, str) for argument in fixed_argv
    ):
        return unusable("invocation fixed_argv malformed")
    timeout_seconds = spec.get("timeout_seconds")
    if timeout_seconds is not None and (
        type(timeout_seconds) is not int or timeout_seconds < 1 or timeout_seconds > 86400
    ):
        return unusable("invocation timeout_seconds must be an integer from 1 to 86400")
    kind = spec.get("kind")
    address: str | None = None
    relative = Path(str(spec.get("path", "")))
    if kind in ("executable", "python") and (
        relative.is_absolute() or ".." in relative.parts
        or not (repo / relative).resolve().is_relative_to(repo.resolve())
    ):
        return unusable("invocation path escapes provider checkout")
    if kind == "executable":
        candidate = repo / relative
        if candidate.is_file():
            address = str(candidate)
    elif kind == "python":
        candidate = repo / relative
        if candidate.is_file() and candidate.suffix == ".py":
            address = "python:" + str(candidate)
    elif kind == "binary":
        address = shutil.which(str(spec.get("name", "")))
    if address is None:
        return unusable("invocation target not present: %s"
                        % (spec.get("path") if kind != "binary"
                           else spec.get("name", "")))
    toolchain_address: str | None = None
    toolchain_env = str(spec.get("toolchain_env", "MNCS"))
    toolchain = spec.get("toolchain")
    if isinstance(toolchain, dict):
        toolchain_address = _selected_repository_toolchain(
            toolchain, workspace, repository_roots
        )
    elif isinstance(toolchain, str) and toolchain:
        raw = Path(toolchain)
        candidate = raw if raw.is_absolute() else workspace / raw
        if candidate.is_file():
            toolchain_address = str(candidate)
    if ((isinstance(toolchain, dict) or isinstance(toolchain, str) and toolchain)
            and toolchain_address is None):
        resolution_issue = _repository_toolchain_resolution_issue(
            toolchain, workspace, repository_roots,
            environment_name=toolchain_env,
        )
        return unusable(
            f"toolchain unresolvable in authorized checkout closure: {toolchain!r}",
            resolution_issue,
        )
    fixed_env: dict[str, str] = {}
    declared_toolchains = spec.get("toolchains", {})
    if not isinstance(declared_toolchains, dict):
        return unusable("invocation toolchains must be an environment-name mapping")
    for variable, selection in declared_toolchains.items():
        if (not isinstance(variable, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", variable)
                or variable in _PROTECTED_TOOLCHAIN_ENV):
            return unusable("invalid or protected invocation toolchain environment name")
        selected = _selected_repository_toolchain(selection, workspace, repository_roots)
        if selected is None:
            resolution_issue = _repository_toolchain_resolution_issue(
                selection, workspace, repository_roots,
                environment_name=variable,
            )
            return unusable(
                f"composition toolchain unresolvable in authorized checkout closure: {selection!r}",
                resolution_issue,
            )
        fixed_env[variable] = selected
    adapter_library_paths: list[str] = []
    raw_roots = spec.get("adapter_library_paths", [])
    if isinstance(raw_roots, list):
        base = repo.resolve()
        for root in raw_roots:
            if not isinstance(root, str) or not root:
                continue
            relative_root = Path(root)
            if relative_root.is_absolute() or ".." in relative_root.parts:
                continue
            try:
                candidate_root = (repo / relative_root).resolve()
                candidate_root.relative_to(base)
            except (OSError, ValueError):
                continue
            if candidate_root.is_dir():
                adapter_library_paths.append(str(candidate_root))
    return {"address": address, "toolchain_address": toolchain_address,
            "toolchain_env": toolchain_env, "fixed_argv": list(fixed_argv),
            "adapter_library_paths": adapter_library_paths, "fixed_env": fixed_env,
            "timeout_seconds": timeout_seconds, "addressing": "descriptor"}


def probe_availability(binding: dict[str, Any]) -> dict[str, Any]:
    """Observe whether the bound address is currently invocable (no side effects)."""
    applicability = binding.get("applicability")
    if isinstance(applicability, dict) and applicability.get("status") == "inapplicable":
        result = dict(binding)
        result["availability"] = {
            "status": "unavailable",
            "reason": str(applicability.get("reason", "provider is inapplicable")),
            "code": "provider-inapplicable",
            "verification": "source-control-applicability",
            "observed_at": utcnow(),
        }
        return result
    address = binding.get("address")
    awaitable = dict(binding)
    target = (
        address[len("python:"):] if isinstance(address, str) and address.startswith("python:")
        else address
    )
    resolved = shutil.which(target) if isinstance(target, str) and "/" not in target else target
    python_script = isinstance(address, str) and address.startswith("python:")
    usable = bool(isinstance(resolved, str) and resolved and Path(resolved).is_file()
                  and os.access(resolved, os.R_OK if python_script else os.X_OK))
    toolchain = binding.get("toolchain_address")
    missing_composed = [value for value in binding.get("fixed_env", {}).values()
                        if isinstance(value, str) and Path(value).is_absolute() and not Path(value).exists()]
    if missing_composed:
        usable = False
        reason = f"bound composition substrate is missing: {missing_composed[0]}"
        code = "toolchain-missing"
    elif toolchain and not Path(toolchain).exists():
        usable = False
        reason = f"bound toolchain is missing: {toolchain}"
        code = "toolchain-missing"
    elif not usable:
        if address is None and binding.get("entrypoint") == "undeclared":
            detail = (binding.get("provenance") or {}).get("addressing_detail")
            if detail:
                code = "provider-invocation-unresolvable"
                reason = (f"{binding.get('provider')} declares invocation for "
                          f"{binding.get('capability')} but it cannot resolve: {detail}")
            else:
                code = "provider-invocation-undeclared"
                reason = f"{binding.get('provider')} must publish an invocation descriptor for {binding.get('capability')}; source fingerprints are not commands"
        else:
            reason = f"no usable executable for entrypoint {binding.get('entrypoint')!r} at {address!r}"
            code = "executable-unavailable"
    else:
        reason = f"invocation substrate present at {address}; provider readiness not yet verified"
        code = "executable-present"
    availability_status = (
        "available" if usable else
        "unknown" if code == "provider-invocation-undeclared" else
        "unavailable"
    )
    if usable:
        awaitable["availability"] = {
            "status": availability_status,
            "reason": reason,
            "code": code,
            "verification": "substrate",
            "observed_at": utcnow(),
        }
    else:
        awaitable["availability"] = {
            "status": availability_status,
            "reason": reason,
            "code": code,
            "verification": "substrate",
            "observed_at": utcnow(),
        }
    awaitable["availability"]["substrate_key"] = availability_substrate_key(binding)
    provenance = binding.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    resolution_issue = _validated_invocation_resolution_issue(
        provenance.get("addressing_resolution_issue"),
    )
    if (resolution_issue is not None
            and awaitable["availability"].get("code")
            == "provider-invocation-unresolvable"):
        awaitable["availability"]["resolution_issue"] = resolution_issue
    return awaitable


def availability_substrate_key(binding: dict[str, Any]) -> str:
    """Cheap exact-path change key for reusing a prior availability probe.

    This is a staleness signal, not build provenance or an executable
    attestation. Provider/build identities are established by their own
    receipts and content digests.
    """
    address = binding.get("address")
    raw = address[len("python:"):] if isinstance(address, str) and address.startswith("python:") else address
    resolved = shutil.which(raw) if isinstance(raw, str) and "/" not in raw else raw
    paths: dict[str, Any] = {}
    for label, value in [("address", resolved),
                         ("toolchain", binding.get("toolchain_address")),
                         *[(f"fixed-env:{key}", value)
                           for key, value in sorted((binding.get("fixed_env") or {}).items())]]:
        if not isinstance(value, str) or not value:
            paths[label] = value
            continue
        path = Path(value)
        if not path.is_absolute():
            paths[label] = {"path": value, "resolved": shutil.which(value)}
            continue
        try:
            stat = path.stat()
            link = path.lstat()
            paths[label] = {
                "path": str(path),
                "stat": [stat.st_dev, stat.st_ino, stat.st_mode, stat.st_size,
                         stat.st_mtime_ns, stat.st_ctime_ns],
                "link": [link.st_dev, link.st_ino, link.st_mode,
                         link.st_mtime_ns, link.st_ctime_ns],
            }
        except OSError:
            paths[label] = {"path": str(path), "missing": True}
    return digest_hex({"kind": "mncs-capability-substrate-key/1", "paths": paths})


def discover_capabilities(
    workspace_root: Path | str,
    *,
    repository_roots: dict[str, Path | str] | None = None,
    checkout_facts: dict[str, dict[str, Any]] | None = None,
    runtime_toolchain_roots: dict[str, Path | str] | None = None,
    runtime_toolchain_facts: dict[str, dict[str, Any]] | None = None,
    language_binary: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Build bindings from repository declarations.

    When ``repository_roots`` is supplied, it is the complete provider set:
    no workspace-root provider or PATH fallback is considered. Separately,
    ``runtime_toolchain_roots`` may bind repository roots explicitly declared
    as toolchains by those providers. They can resolve invocation inputs but
    never add provider capabilities or write targets.
    """
    root = Path(workspace_root).resolve()
    if language_binary is not None:
        language_bin = str(Path(language_binary).resolve()) if Path(language_binary).is_file() else ""
    elif repository_roots is not None:
        language_root = (
            repository_roots.get("mncs-language")
            or (runtime_toolchain_roots or {}).get("mncs-language")
        )
        if language_root is None:
            language_bin = ""
        else:
            candidates = (
                Path(language_root) / "target" / "release" / "mncs",
                Path(language_root) / "target" / "debug" / "mncs",
            )
            language_bin = next(
                (str(path.resolve()) for path in candidates if path.is_file()), ""
            )
    else:
        language_root = root if root.name == "mncs-language" else root / "mncs-language"
        release_bin = language_root / "target" / "release" / "mncs"
        debug_bin = language_root / "target" / "debug" / "mncs"
        language_bin = (
            str(release_bin) if release_bin.is_file()
            else str(debug_bin) if debug_bin.is_file()
            else ""
        )
    bindings: list[dict[str, Any]] = []
    if repository_roots is None:
        try:
            repos = ([root] if ((root / ".git").exists()
                               or local_project_registration(root) is not None) else
                     sorted(path for path in root.iterdir()
                            if path.is_dir() and not path.is_symlink()
                            and ((path / ".git").exists()
                                 or local_project_registration(path) is not None)))
        except OSError:
            return bindings
    else:
        repos = []
        for repository, raw_path in sorted(repository_roots.items()):
            candidate = Path(raw_path)
            if candidate.is_symlink():
                raise CapabilityError(f"selected checkout for {repository} is a symbolic link")
            path = candidate.resolve()
            try:
                path.relative_to(root)
            except ValueError as error:
                facts = (checkout_facts or {}).get(repository, {})
                grant_backed_checkout = (
                    isinstance(facts, dict)
                    and facts.get("source_ref") == "authenticated-scope-grant"
                    and facts.get("path") == str(path)
                    and isinstance(facts.get("checkout_identity"), str)
                    and bool(facts.get("checkout_identity"))
                    and isinstance(facts.get("git_common_directory_identity"), str)
                    and bool(facts.get("git_common_directory_identity"))
                )
                if not grant_backed_checkout:
                    raise CapabilityError(
                        f"selected checkout for {repository} escapes workspace root"
                    ) from error
            if not path.is_dir():
                raise CapabilityError(f"selected checkout for {repository} is unavailable")
            repos.append(path)
    invocation_roots: dict[str, Path | str] | None = None
    if repository_roots is not None:
        invocation_roots = dict(runtime_toolchain_roots or {})
        invocation_roots.update(repository_roots)
        for repository, raw_path in (runtime_toolchain_roots or {}).items():
            candidate = Path(raw_path)
            if candidate.is_symlink():
                raise CapabilityError(
                    f"runtime toolchain checkout for {repository} is a symbolic link"
                )
            resolved = candidate.resolve()
            try:
                resolved.relative_to(root)
            except ValueError as error:
                raise CapabilityError(
                    f"runtime toolchain checkout for {repository} escapes workspace root"
                ) from error
            if not resolved.is_dir():
                raise CapabilityError(
                    f"runtime toolchain checkout for {repository} is unavailable"
                )
    # One immutable observation per dependency for this discovery operation.
    # Bindings reference these in memory; the default JSON contract still
    # expands them, while the explicit compact view emits shared references.
    dependency_records = {
        name: {key: facts.get(key) for key in (
            "repository", "observed_path", "branch", "head", "clean",
            "checkout_identity", "git_common_directory_identity", "source_ref",
            "read_only", "declared_by", "version_control", "project_identity",
            "content_digest")}
        for name, facts in (runtime_toolchain_facts or {}).items()
    }
    dependency_groups = {}
    for repo in repos:
        discovered = [
            *_from_semantic_contracts(repo, root, language_bin, invocation_roots),
            *_from_manifest(repo, root, language_bin, invocation_roots),
            *_from_verification_inventory(repo),
        ]
        repository = next(
            (name for name, selected in (repository_roots or {}).items()
             if Path(selected).resolve() == repo),
            repo.name,
        )
        facts = (checkout_facts or {}).get(repository)
        if facts is None:
            local = local_project_registration(repo)
            facts = ({"version_control": "none", "project_identity": local["identity"]}
                     if local is not None else {"version_control": "git"})
        provider_context = {"version_control": facts.get("version_control", "git")}
        for key in ("project_identity", "content_digest", "checkout_identity",
                    "git_common_directory_identity"):
            if isinstance(facts.get(key), str):
                provider_context[key] = facts[key]
        for binding in discovered:
            binding["provider_context"] = dict(provider_context)
            if binding.get("requires_git") is True and provider_context["version_control"] != "git":
                binding["applicability"] = {
                    "status": "inapplicable",
                    "reason": "provider declaration requires Git, but the selected project has no Git checkout",
                    "required_source_control": "git",
                    "observed_source_control": provider_context["version_control"],
                }
            else:
                binding["applicability"] = {
                    "status": "applicable",
                    "reason": "provider declaration supports the selected project context",
                    "required_source_control": "git" if binding.get("requires_git") else None,
                    "observed_source_control": provider_context["version_control"],
                }
        if facts is not None:
            checkout_provenance = {
                key: facts.get(key)
                for key in ("path", "branch", "head", "clean", "source_ref",
                            "authoritative_head", "version_control", "project_identity",
                            "content_digest", "checkout_identity",
                            "git_common_directory_identity")
            }
            for binding in discovered:
                binding.setdefault("provenance", {})["checkout"] = checkout_provenance
        runtime_facts = runtime_toolchain_facts or {}
        for binding in discovered:
            addresses = [binding.get("toolchain_address")]
            provider_address = binding.get("address")
            if isinstance(provider_address, str) and provider_address.startswith("python:"):
                provider_address = provider_address[len("python:"):]
            addresses.append(provider_address)
            fixed_env = binding.get("fixed_env")
            if isinstance(fixed_env, dict):
                addresses.extend(fixed_env.values())
            selected_dependencies = []
            for dependency, dependency_facts in sorted(runtime_facts.items()):
                dependency_root = dependency_facts.get("path")
                if not isinstance(dependency_root, str):
                    continue
                resolved_root = Path(dependency_root).resolve()
                refers_to_dependency = False
                for address in addresses:
                    if not isinstance(address, str):
                        continue
                    try:
                        Path(address).resolve().relative_to(resolved_root)
                    except (OSError, ValueError):
                        continue
                    refers_to_dependency = True
                    break
                if not refers_to_dependency:
                    continue
                selected_dependencies.append(dependency)
            if selected_dependencies:
                group_key = tuple(selected_dependencies)
                if group_key not in dependency_groups:
                    dependency_groups[group_key] = [dependency_records[name]
                                                     for name in selected_dependencies]
                binding.setdefault("provenance", {})[
                    "toolchain_checkouts"
                ] = dependency_groups[group_key]
        bindings.extend(_coalesce_addressed_binding_declarations(discovered))
    bindings.sort(key=lambda item: (item["provider"], item["capability"]))
    return bindings


def declared_consumed_contract_declarations(
    consumer_repository_roots: dict[str, Path | str],
) -> dict[str, list[dict[str, Any]]]:
    """Return bounded provider contract declarations from selected repositories.

    A consumer declaration identifies a capability dependency, but does not
    by itself add a provider to the selected checkout or grant mutation
    authority. Environment uses this bounded view to resolve explicitly
    declared dependencies and applies the provider's effect policy separately.
    """
    declarations_by_capability: dict[str, list[dict[str, Any]]] = {}
    for consumer, raw_root in sorted(consumer_repository_roots.items()):
        root = Path(raw_root)
        manifest_path = root / ".mncs" / "project.json"
        try:
            if root.is_symlink() or not root.is_dir():
                continue
            raw = manifest_path.read_bytes()
            if len(raw) > 4 * 1024 * 1024:
                continue
            manifest = json.loads(raw)
        except (OSError, ValueError):
            continue
        contracts = manifest.get("contracts") if isinstance(manifest, dict) else None
        consumes = contracts.get("consumes") if isinstance(contracts, dict) else None
        if not isinstance(consumes, list) or len(consumes) > 256:
            continue
        for item in consumes:
            reference = item.get("contract") if isinstance(item, dict) else None
            if not isinstance(reference, str) or len(reference) > 256:
                continue
            provider, separator, contract = reference.partition(".")
            if (not separator
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", provider)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", contract)):
                continue
            capability = f"{provider}:{contract}"
            declaration: dict[str, Any] = {"consumer": consumer}
            effects = item.get("effects")
            if (isinstance(effects, list)
                    and len(effects) <= 8
                    and all(isinstance(effect, str) and len(effect) <= 32
                            for effect in effects)):
                declaration["effects"] = list(effects)
            scope = item.get("scope")
            if isinstance(scope, str) and len(scope) <= 256:
                declaration["scope"] = scope
            declarations_by_capability.setdefault(capability, []).append(declaration)
    return {
        capability: sorted(
            declarations,
            key=lambda declaration: (
                str(declaration.get("consumer", "")),
                str(declaration.get("scope", "")),
                tuple(declaration.get("effects", [])),
            ),
        )
        for capability, declarations in sorted(declarations_by_capability.items())
    }


def declared_consumed_contracts(
    consumer_repository_roots: dict[str, Path | str],
) -> dict[str, list[str]]:
    """Return provider capabilities named by selected repository contracts."""
    declarations = declared_consumed_contract_declarations(
        consumer_repository_roots,
    )
    return {
        capability: sorted({
            str(declaration["consumer"])
            for declaration in rows
            if isinstance(declaration.get("consumer"), str)
        })
        for capability, rows in declarations.items()
    }


def _coalesce_addressed_binding_declarations(
    bindings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Use one callable binding when declarations for one contract complement each other."""
    groups: dict[str, list[dict[str, Any]]] = {}
    ungrouped: list[dict[str, Any]] = []
    for binding in bindings:
        binding_id = binding.get("binding_id")
        if not isinstance(binding_id, str) or not binding_id:
            ungrouped.append(binding)
            continue
        groups.setdefault(binding_id, []).append(binding)

    semantic_fields = (
        "provider", "capability", "contract_revision", "provider_root",
        "effects", "event_types", "shareable_artifacts", "output_limit_bytes",
        "requires_git",
    )
    result = list(ungrouped)
    for group in groups.values():
        if len(group) < 2:
            result.extend(group)
            continue
        addressed = [
            item for item in group
            if isinstance(item.get("address"), str) and item["address"]
            and isinstance(item.get("provenance"), dict)
            and item["provenance"].get("addressing") in {"descriptor", "bootstrap"}
        ]
        if len(addressed) != 1:
            result.extend(group)
            continue
        has_unaddressed_invocation = any(
            item is not addressed[0]
            and isinstance(item.get("provenance"), dict)
            and item["provenance"].get("declared_invocation") is not False
            for item in group
        )
        if has_unaddressed_invocation:
            result.extend(group)
            continue
        baseline = tuple(
            json.dumps(group[0].get(key), sort_keys=True, separators=(",", ":"))
            for key in semantic_fields
        )
        if any(
            tuple(json.dumps(item.get(key), sort_keys=True, separators=(",", ":"))
                  for key in semantic_fields) != baseline
            for item in group[1:]
        ):
            result.extend(group)
            continue

        selected = dict(addressed[0])
        selected_provenance = selected.get("provenance")
        selected_provenance = (
            dict(selected_provenance)
            if isinstance(selected_provenance, dict) else {}
        )
        declarations = []
        seen_declarations: set[str] = set()
        for item in group:
            provenance = item.get("provenance")
            provenance = provenance if isinstance(provenance, dict) else {}
            declaration = {
                "source": provenance.get("source"),
                "addressing": provenance.get("addressing"),
                "addressing_detail": provenance.get("addressing_detail"),
                "declared_invocation": provenance.get("declared_invocation"),
                "address_present": bool(item.get("address")),
                "kind": provenance.get("kind"),
                "stability": provenance.get("stability"),
                "provider_declared_status": provenance.get("status"),
                "provider_declared_evidence_path": provenance.get(
                    "provider_declared_evidence_path",
                ),
            }
            declaration_key = json.dumps(
                declaration, sort_keys=True, separators=(",", ":"),
            )
            if declaration_key not in seen_declarations:
                seen_declarations.add(declaration_key)
                declarations.append(declaration)
        selected_provenance["coalesced_declaration_count"] = len(group)
        selected_provenance["coalesced_declarations"] = declarations[:8]
        selected["provenance"] = selected_provenance
        result.append(selected)
    return result


def _from_verification_inventory(repo: Path) -> list[dict[str, Any]]:
    """Bind safe, repository-owned Python integration obligations.

    The repository manifest names the inventory and each inventory entry
    names its executor. Environment exposes that declared executor as a
    capability; it does not reinterpret the test or verification semantics.
    Only a direct Python script owned by the same checkout is addressable.
    """
    manifest_path = repo / ".mncs" / "project.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    verification = manifest.get("verification") if isinstance(manifest, dict) else None
    inventory_name = (
        verification.get("obligation_inventory")
        if isinstance(verification, dict) else None
    )
    if not isinstance(inventory_name, str) or not inventory_name:
        return []
    relative_inventory = Path(inventory_name)
    if relative_inventory.is_absolute() or ".." in relative_inventory.parts:
        return []
    inventory_path = (repo / relative_inventory).resolve()
    try:
        inventory_path.relative_to(repo.resolve())
        inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
    except (ValueError, OSError, json.JSONDecodeError):
        return []
    if not isinstance(inventory, dict) or inventory.get("repository") != manifest.get("repository"):
        return []
    obligations = inventory.get("obligations")
    if not isinstance(obligations, list):
        return []
    inventory_digest = digest_hex(inventory)
    out: list[dict[str, Any]] = []
    for obligation in obligations:
        if not isinstance(obligation, dict):
            continue
        identity = obligation.get("identity")
        executor = obligation.get("executor")
        if not isinstance(identity, str) or not identity or not isinstance(executor, dict):
            continue
        if executor.get("provider") != manifest.get("repository"):
            continue
        if executor.get("kind") != "external_integration":
            continue
        argv = executor.get("argv")
        if not isinstance(argv, list) or len(argv) < 2:
            continue
        interpreter = str(argv[0])
        suffix_by_interpreter = {"python3": ".py", "bash": ".sh"}
        suffix = suffix_by_interpreter.get(interpreter)
        if suffix is None:
            continue
        script_relative = Path(str(argv[1]))
        if (script_relative.is_absolute() or ".." in script_relative.parts
                or script_relative.suffix != suffix):
            continue
        script = (repo / script_relative).resolve()
        try:
            script.relative_to(repo.resolve())
        except ValueError:
            continue
        if not script.is_file():
            continue
        working_directory = str(executor.get("working_directory", "."))
        relative_working_directory = Path(working_directory)
        if relative_working_directory.is_absolute() or ".." in relative_working_directory.parts:
            continue
        working_root = (repo / relative_working_directory).resolve()
        try:
            working_root.relative_to(repo.resolve())
        except ValueError:
            continue
        if not working_root.is_dir():
            continue
        timeout = executor.get("timeout_seconds", 120)
        if type(timeout) is not int or timeout < 1 or timeout > 86400:
            continue
        entrypoint = str(executor.get("entrypoint", f"{interpreter} {script_relative.as_posix()}"))
        if interpreter == "python3":
            address = "python:" + str(script)
            fixed_argv = [str(item) for item in argv[2:]]
        else:
            address = shutil.which(interpreter)
            if not address:
                continue
            fixed_argv = [str(script), *[str(item) for item in argv[2:]]]
        revision = digest_hex({
            "inventory": inventory_digest,
            "obligation": obligation,
            "script": str(script_relative),
        })
        # Providers may attest verification-only effects: the executor
        # observes the checkout and writes solely to declared ephemeral
        # roots (plus session scratch). Anything else keeps write
        # effects and the owned-or-pristine bar. The attestation is
        # enforced, not trusted: verification confines post-run state.
        declared_effects = executor.get("effects")
        ephemeral = executor.get("ephemeral_roots")
        if declared_effects == ["verify"] and (
                ephemeral is None or (
                    isinstance(ephemeral, list) and all(
                        isinstance(root, str) and root
                        and not root.startswith("/")
                        and ".." not in Path(root).parts
                        for root in ephemeral))):
            effects = ["verify"]
        else:
            effects = ["write"]
            ephemeral = None
        shareable_artifacts = _validated_shareable_artifacts(
            executor.get("shareable_artifacts", [])
        )
        if shareable_artifacts is None:
            continue
        capability = f"{manifest['repository']}:verification-executor/{identity}"
        out.append(bind(
            provider=str(manifest["repository"]),
            capability=capability,
            contract_revision=revision,
            entrypoint=entrypoint,
            address=address,
            effects=effects,
            shareable_artifacts=shareable_artifacts,
            event_types=["verification.completed"],
            provenance={
                "source": str(relative_inventory),
                "obligation_identity": identity,
                "executor_identity": digest_hex(executor),
                "inventory_revision": inventory.get("revision"),
                "working_directory": working_directory,
                "addressing": "declared-verification-inventory",
                "ephemeral_roots": sorted(set(ephemeral or [])),
            },
            provider_root=str(repo.resolve()),
            fixed_argv=fixed_argv,
            timeout_seconds=timeout,
            working_directory=str(working_root),
        ))
    return out


def normalize_provider_evidence_path(value: Any) -> str | None:
    """Accept only bounded repository-relative provider evidence pointers."""
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    path = PurePosixPath(value)
    if (path.is_absolute() or "\\" in value
            or any(ord(character) < 0x20 or ord(character) == 0x7f
                   for character in value)
            or path.as_posix() != value
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        return None
    return value


def _from_semantic_contracts(
    repo: Path,
    workspace: Path,
    language_bin: str,
    repository_roots: dict[str, Path | str] | None = None,
) -> list[dict[str, Any]]:
    path = repo / "family-semantic-contracts-v1.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []
    repository_id = str(payload.get("repository_id", repo.name))
    out = []
    provides = payload.get("provides")
    if not isinstance(provides, list):
        return []
    for entry in provides:
        if not isinstance(entry, dict):
            continue
        contract = entry.get("contract_identity")
        if not isinstance(contract, str) or not contract:
            continue
        entrypoint = entry.get("canonical_entrypoint")
        declared = descriptor_invocation(
            entry,
            repo,
            workspace,
            ({name: Path(selected) for name, selected in repository_roots.items()}
             if repository_roots is not None else None),
        )
        if declared["addressing"] == "descriptor":
            address = declared["address"]
            addressing = "descriptor"
            entrypoint = entrypoint or address
        elif isinstance(entry.get("invocation"), dict):
            # A declared exact toolchain that cannot be resolved must not
            # silently fall through to the ambient PATH compiler.
            address = None
            addressing = "none"
        else:
            address = _address(entrypoint, workspace, language_bin)
            addressing = "bootstrap" if address else "none"
        effects = entry.get("effects", ["read"])
        if (not isinstance(effects, list) or not effects
                or any(effect not in {"read", "verify", "write", "execute", "publish"}
                       for effect in effects)):
            continue
        requires_git = entry.get("requires_git", False)
        if type(requires_git) is not bool:
            continue
        shareable_artifacts = entry.get("shareable_artifacts", [])
        if (not isinstance(shareable_artifacts, list)
                or any(not isinstance(name, str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                       or name in {".", ".."}
                       for name in shareable_artifacts)
                or len(set(shareable_artifacts)) != len(shareable_artifacts)):
            continue
        output_limit_bytes = entry.get("output_limit_bytes")
        if (output_limit_bytes is not None
                and (type(output_limit_bytes) is not int
                     or output_limit_bytes < 1
                     or output_limit_bytes > MAX_OUTPUT_LIMIT_BYTES)):
            continue
        provider_evidence_path = normalize_provider_evidence_path(
            entry.get("evidence"),
        )
        provenance = {
            "source": f"{repo.name}/family-semantic-contracts-v1.json",
            "status": entry.get("status"), "addressing": addressing,
            "addressing_detail": declared.get("detail"),
            "kind": entry.get("kind"),
            "stability": entry.get("stability"),
            "declared_invocation": isinstance(
                entry.get("invocation"), dict,
            ),
            "adapter_library_paths": declared["adapter_library_paths"],
        }
        resolution_issue = _validated_invocation_resolution_issue(
            declared.get("resolution_issue"),
        )
        if resolution_issue is not None:
            provenance["addressing_resolution_issue"] = resolution_issue
        if provider_evidence_path is not None:
            provenance["provider_declared_evidence_path"] = (
                provider_evidence_path
            )
        record = bind(
            provider=repository_id,
            capability=contract,
            contract_revision=str(entry.get("contract_revision", "unknown")),
            entrypoint=str(entrypoint) if entrypoint else "undeclared",
            address=address,
            toolchain_address=declared["toolchain_address"],
            toolchain_env=declared["toolchain_env"],
            fixed_argv=declared["fixed_argv"],
            fixed_env=declared["fixed_env"],
            effects=[str(effect) for effect in effects],
            requires_git=requires_git,
            event_types=["unknown"],
            timeout_seconds=declared["timeout_seconds"],
            output_limit_bytes=output_limit_bytes,
            provenance=provenance,
            provider_root=str(repo),
        )
        out.append(record)
    return out


def _from_manifest(
    repo: Path,
    workspace: Path,
    language_bin: str,
    repository_roots: dict[str, Path | str] | None = None,
) -> list[dict[str, Any]]:
    path = repo / ".mncs" / "project.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []
    repository_id = str(payload.get("repository", repo.name))
    out = []
    contracts = payload.get("contracts", {})
    provides = contracts.get("provides") if isinstance(contracts, dict) else None
    declared_tests = contracts.get("tests") if isinstance(contracts, dict) else None
    if not isinstance(declared_tests, list):
        declared_tests = []
    if not isinstance(provides, list):
        provides = []
    for entry in provides:
        if not isinstance(entry, dict):
            continue
        contract = entry.get("contract")
        if not isinstance(contract, str) or not contract:
            continue
        # A fingerprint names source evidence, not an invocation protocol.
        # Only provider-declared invocation blocks make a manifest callable.
        declared = descriptor_invocation(
            entry,
            repo,
            workspace,
            ({name: Path(selected) for name, selected in repository_roots.items()}
             if repository_roots is not None else None),
        )
        address: str | None = declared["address"]
        addressing = declared["addressing"]
        entrypoint = address or "undeclared"
        bootstrap = MANIFEST_BOOTSTRAP_INVOCATIONS.get((repository_id, contract))
        if not isinstance(entry.get("invocation"), dict) and bootstrap is not None:
            declared = descriptor_invocation({"invocation": bootstrap}, repo, workspace, repository_roots)
            address = declared["address"]
            addressing = "bootstrap" if address else "none"
            entrypoint = "mncs-registry-context"
        effects = entry.get("effects", ["read"])
        if (not isinstance(effects, list) or not effects
                or any(effect not in {"read", "verify", "write", "execute", "publish"}
                       for effect in effects)):
            continue
        requires_git = entry.get("requires_git", False)
        if type(requires_git) is not bool:
            continue
        shareable_artifacts = entry.get("shareable_artifacts", [])
        if (not isinstance(shareable_artifacts, list)
                or any(not isinstance(name, str)
                       or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name)
                       or name in {".", ".."}
                       for name in shareable_artifacts)
                or len(set(shareable_artifacts)) != len(shareable_artifacts)):
            continue
        output_limit_bytes = entry.get("output_limit_bytes")
        if (output_limit_bytes is not None
                and (type(output_limit_bytes) is not int
                     or output_limit_bytes < 1
                     or output_limit_bytes > MAX_OUTPUT_LIMIT_BYTES)):
            continue
        record = bind(
            provider=repository_id,
            capability=f"{repository_id}:{contract}",
            contract_revision=str(entry.get("version", "unknown")),
            entrypoint=entrypoint,
            address=address,
            toolchain_address=declared["toolchain_address"],
            toolchain_env=declared["toolchain_env"],
            fixed_argv=declared["fixed_argv"],
            fixed_env=declared["fixed_env"],
            effects=list(effects),
            requires_git=requires_git,
            shareable_artifacts=list(shareable_artifacts),
            event_types=["unknown"],
            timeout_seconds=declared["timeout_seconds"],
            output_limit_bytes=output_limit_bytes,
            provenance={
                "source": f"{repo.name}/.mncs/project.json",
                "kind": entry.get("kind"),
                "stability": entry.get("stability"),
                "addressing": addressing,
                "declared_invocation": isinstance(
                    entry.get("invocation"), dict,
                ),
                "manifest_tests": declared_tests,
                "addressing_detail": declared.get("detail"),
                **({"addressing_resolution_issue": issue}
                   if (issue := _validated_invocation_resolution_issue(
                       declared.get("resolution_issue"),
                   )) is not None else {}),
                "artifact_contract": entry.get("artifact_contract"),
            },
            provider_root=str(repo),
        )
        out.append(record)
    out.extend(_manifest_test_bindings(
        repo, repository_id, payload, declared_tests, workspace, repository_roots
    ))
    return out


def _manifest_test_bindings(
    repo: Path,
    repository_id: str,
    manifest: dict[str, Any],
    tests: list[Any],
    workspace: Path,
    repository_roots: dict[str, Path | str] | None,
) -> list[dict[str, Any]]:
    """Bind repository-declared test commands to their selected checkout.

    Test commands are fixed argv, run from the provider checkout, and carry
    write effects because build tools may update local caches or test outputs.
    Environment checks the selected checkout's proposal eligibility or the
    scoped lease needed for shared mutable state; an isolated non-main
    worktree does not require a persistent claim.
    """
    manifest_revision = digest_hex(manifest)
    out: list[dict[str, Any]] = []
    for test in tests:
        if not isinstance(test, dict):
            continue
        identity = test.get("test")
        command = test.get("command")
        argv = command.get("argv") if isinstance(command, dict) else None
        if (not isinstance(identity, str) or not identity
                or not isinstance(argv, list) or not argv
                or not all(isinstance(item, str) and item for item in argv)):
            continue
        address = shutil.which(argv[0])
        if not address:
            continue
        timeout = command.get("timeout_seconds", 120)
        if type(timeout) is not int or timeout < 1 or timeout > 86400:
            continue
        fixed_env = command.get("environment", {})
        if not isinstance(fixed_env, dict) or len(fixed_env) > 32:
            continue
        protected_env = {
            "PATH", "HOME", "LD_PRELOAD", "LD_LIBRARY_PATH",
            "DYLD_INSERT_LIBRARIES", "PYTHONHOME", "PYTHONSTARTUP",
            "PYTHONINSPECT", "BASH_ENV", "ENV",
        }
        if any(
            not isinstance(key, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key)
            or key in protected_env
            or not isinstance(value, str)
            or len(value) > 4096
            or "\x00" in value
            for key, value in fixed_env.items()
        ):
            continue
        declared_toolchains = command.get("toolchains", {})
        if not isinstance(declared_toolchains, dict) or len(declared_toolchains) > 32:
            continue
        roots = (
            {name: Path(selected) for name, selected in repository_roots.items()}
            if repository_roots is not None else None
        )
        resolved_toolchains: dict[str, str] = {}
        for variable, selection in declared_toolchains.items():
            if (not isinstance(variable, str)
                    or not re.fullmatch(r"[A-Z][A-Z0-9_]*", variable)
                    or variable in _PROTECTED_TOOLCHAIN_ENV):
                resolved_toolchains = {}
                break
            selected = _selected_repository_toolchain(selection, workspace, roots)
            if selected is None:
                resolved_toolchains = {}
                break
            resolved_toolchains[variable] = selected
        if declared_toolchains and not resolved_toolchains:
            continue
        # A selected repository toolchain is authoritative over a fixed
        # manifest value for the same variable, matching provider invocation
        # bindings and preventing stale paths from shadowing selected roots.
        fixed_env = {str(key): str(value) for key, value in fixed_env.items()}
        fixed_env.update(resolved_toolchains)
        toolchain = command.get("toolchain")
        toolchain_address: str | None = None
        toolchain_env: str | None = None
        if toolchain is not None:
            declared_env = command.get("toolchain_env")
            if (
                not isinstance(toolchain, dict)
                or not isinstance(declared_env, str)
                or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", declared_env)
                or declared_env in protected_env
            ):
                continue
            toolchain_address = _selected_repository_toolchain(
                toolchain, workspace, roots
            )
            if toolchain_address is None:
                continue
            toolchain_env = declared_env
        revision = digest_hex({"manifest": manifest_revision, "test": test})
        coverage = test.get("covers", [])
        invalidation_dependencies = test.get("invalidation_dependencies", [])
        out.append(bind(
            provider=repository_id,
            capability=f"{repository_id}:test/{identity}",
            contract_revision=revision,
            entrypoint=" ".join(argv),
            address=address,
            effects=["write"],
            event_types=["verification.completed"],
            provenance={
                "source": f"{repo.name}/.mncs/project.json",
                "kind": "manifest-test-command",
                "test_identity": identity,
                "coverage": list(coverage) if isinstance(coverage, list) else [],
                "invalidation_dependencies": (
                    list(invalidation_dependencies)
                    if isinstance(invalidation_dependencies, list) else []
                ),
                "addressing": "fixed-manifest-argv",
            },
            provider_root=str(repo.resolve()),
            fixed_argv=[str(item) for item in argv[1:]],
            fixed_env=fixed_env,
            toolchain_address=toolchain_address,
            toolchain_env=toolchain_env,
            timeout_seconds=timeout,
            working_directory=str(repo.resolve()),
        ))
    return out


def _address(entrypoint: Any, workspace: Path, language_bin: str) -> str | None:
    if not isinstance(entrypoint, str):
        return None
    for spelling, candidates in ENTRYPOINT_CANDIDATES.items():
        if entrypoint == spelling or entrypoint.startswith(spelling + " ") or entrypoint.startswith(spelling + "/"):
            expanded = [
                candidate.format(language_bin=language_bin, workspace=str(workspace))
                for candidate in candidates
            ]
            if entrypoint == "mncs-registry-context":
                return "python:" + expanded[0]
            return resolve_executable(expanded)
    if entrypoint.startswith("python -m ") or entrypoint.startswith("python:"):
        return "python:" + entrypoint
    return resolve_executable([entrypoint.split()[0]])


def _native_process_runtime(binding, *, base=Path("/run/user")):
    """Supply the owner runtime only to declared Gen-10 process tests on Linux.

    The Control CLI intentionally starts with a minimal environment. systemd
    needs the owner's runtime directory to observe process completion. Never
    infer it from caller arguments or copy bus addresses into the request.
    """
    if not sys.platform.startswith("linux") or "XDG_RUNTIME_DIR" in os.environ:
        return None
    fixed = binding.get("fixed_argv") or []
    flags = fixed[:fixed.index("--")] if "--" in fixed else fixed
    if ((binding.get("provenance") or {}).get("kind") != "manifest-test-command"
            or Path(binding.get("address") or "").name != "mncs-gen10"
            or fixed[:1] != ["run-app"] or "--grant-process" not in flags):
        return None
    uid = os.geteuid()
    root = base / str(uid)
    try:
        info = root.lstat()
        bus = (root / "bus").lstat()
        if (stat.S_ISDIR(info.st_mode) and info.st_uid == uid
                and stat.S_IMODE(info.st_mode) == 0o700
                and stat.S_ISSOCK(bus.st_mode) and bus.st_uid == uid):
            return str(root)
    except OSError:
        pass
    return None


def invoke(
    binding: dict[str, Any],
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    timeout_seconds: int | None = None,
    output_limit_bytes: int = DEFAULT_OUTPUT_LIMIT_BYTES,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Invoke a bound capability (transport only; authority checked by caller).

    Returns a result envelope; provider semantics stay provider-owned.
    Manifest-declared ``fixed_env`` entries are applied first, then the
    binding-resolved toolchain address, then explicit invocation overrides.
    """
    output_limit_bytes = validate_output_limit_bytes(output_limit_bytes)
    address = binding.get("address")
    if not address:
        raise CapabilityError(f"capability {binding.get('capability')} has no bound address")
    if address.startswith("python:"):
        script = address[len("python:"):]
        if script.endswith("__main__.py") and Path(script).is_file():
            command = [sys.executable, "-m", Path(script).parent.name, *binding.get("fixed_argv", []), *argv]
        elif script.endswith(".py") and Path(script).is_file():
            command = [sys.executable, script, *binding.get("fixed_argv", []), *argv]
        else:
            module = script.replace("python -m ", "").split()[0]
            command = [sys.executable, "-m", module, *binding.get("fixed_argv", []), *argv]
    else:
        command = [address, *binding.get("fixed_argv", []), *argv]
    if cwd is None:
        cwd = binding.get("working_directory") or binding.get("provider_root")
    child_env: dict[str, str] | None = None
    toolchain_address = binding.get("toolchain_address")
    toolchain_env = binding.get("toolchain_env")
    fixed_env = binding.get("fixed_env", {})
    runtime = _native_process_runtime(binding)
    if fixed_env or (toolchain_address and toolchain_env) or env or runtime:
        child_env = dict(os.environ)
        if runtime:
            child_env["XDG_RUNTIME_DIR"] = runtime
        if fixed_env:
            child_env.update({str(key): str(value) for key, value in fixed_env.items()})
        if toolchain_address and toolchain_env:
            child_env[str(toolchain_env)] = str(toolchain_address)
        if env:
            child_env.update(env)
    try:
        effective_timeout = timeout_seconds or binding.get("timeout_seconds") or 120
        return _run_bounded(
            binding, command, cwd=str(cwd) if cwd else None,
            timeout_seconds=effective_timeout, output_limit_bytes=output_limit_bytes,
            env=child_env,
        )
    except OSError as error:
        return {
            "binding_id": binding.get("binding_id"),
            "capability": binding.get("capability"),
            "status": "transport-error",
            "returncode": None,
            "stdout": "",
            "stderr": str(error),
            "truncated": False,
        }


def _run_bounded(
    binding: dict[str, Any],
    command: list[str],
    *,
    cwd: str | None,
    timeout_seconds: int,
    output_limit_bytes: int,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a provider with streamed, capped output (never buffer unbounded).

    stdout/stderr are read incrementally; each stream keeps a head window
    and drops the middle, so a chatty provider cannot exhaust memory. Exit
    status and tail diagnostics are always preserved.
    """
    import os
    import selectors
    import signal
    import time

    head_each = output_limit_bytes // 2
    deadline = time.monotonic() + timeout_seconds
    process = subprocess.Popen(
        command, cwd=cwd, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, start_new_session=(os.name == "posix"),
    )
    assert process.stdout is not None and process.stderr is not None
    os.set_blocking(process.stdout.fileno(), False)
    os.set_blocking(process.stderr.fileno(), False)
    buffers = {process.stdout: bytearray(), process.stderr: bytearray()}
    totals = {process.stdout: 0, process.stderr: 0}
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    selector.register(process.stderr, selectors.EVENT_READ)
    timed_out = False
    try:
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            for key, _ in selector.select(timeout=min(remaining, 0.5)):
                try:
                    chunk = os.read(key.fileobj.fileno(), 65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                buffer = buffers[key.fileobj]
                totals[key.fileobj] += len(chunk)
                room = head_each - len(buffer)
                if room > 0:
                    buffer.extend(chunk[:room])
            if process.poll() is not None and not selector.get_map():
                break
    finally:
        if timed_out or process.poll() is None:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
        process.wait()
        selector.close()
        process.stdout.close()
        process.stderr.close()
    stdout = buffers[process.stdout].decode("utf-8", "replace")
    stderr = buffers[process.stderr].decode("utf-8", "replace")
    truncated = totals[process.stdout] > head_each or totals[process.stderr] > head_each
    if timed_out:
        return {
            "binding_id": binding.get("binding_id"),
            "capability": binding.get("capability"),
            "status": "timeout",
            "returncode": None,
            "stdout": stdout,
            "stderr": (stderr + f"\nexceeded {timeout_seconds}s").strip(),
            "truncated": truncated,
        }
    return {
        "binding_id": binding.get("binding_id"),
        "capability": binding.get("capability"),
        "status": "ok" if process.returncode == 0 else "failed",
        "returncode": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated,
    }
