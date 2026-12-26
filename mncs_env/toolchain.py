"""Selected toolchain and library addressing shared by Environment's native transports."""
from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import subprocess

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_VALIDATOR_MARKER_RE = re.compile(r"\boffline\s+validator\b", re.IGNORECASE)
_COMPILER_SUBCOMMAND_RE = re.compile(
    r"\bexperiment\s+(?:run|plan|execute|matrix)\b"
    r"|\bmncs(?:-language)?\s+(?:compile|experiment|call|test)\b"
    r"|^\s*(?:compile|experiment)\b",
    re.MULTILINE,
)
_PROBE_TIMEOUT_SECONDS = 3.0


def sha256_file(path: Path) -> str | None:
    """Return lowercase hex SHA-256 of a regular file, or None if unreadable."""
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            return None
        digester = hashlib.sha256()
        with resolved.open("rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digester.update(chunk)
    except OSError:
        return None
    return digester.hexdigest()


def _normalize_sha256_pin(raw: str | None) -> tuple[bool, str | None]:
    """Return (valid, normalized_hex). When raw is None, no pin is configured."""
    if raw is None:
        return True, None
    normalized = raw.strip().lower()
    if normalized.startswith("sha256:"):
        normalized = normalized[len("sha256:"):]
    if not _SHA256_HEX_RE.fullmatch(normalized):
        return False, None
    return True, normalized


def verify_mncs_binary_pin(
    path: str | Path, *, env: Mapping[str, str] | None = None,
) -> bool:
    """Enforce MNCS_BIN_SHA256 before executing any candidate binary.

    When MNCS_BIN_SHA256 is unset, returns True. When set, fails closed if the
    pin is malformed or does not match the candidate file's SHA-256 digest.
    """
    active_env = os.environ if env is None else env
    pin_raw = active_env.get("MNCS_BIN_SHA256")
    valid_pin, expected = _normalize_sha256_pin(pin_raw)
    if not valid_pin:
        return False
    if expected is None:
        return True
    actual = sha256_file(Path(path))
    if actual is None:
        return False
    return hmac.compare_digest(actual, expected)


@lru_cache(maxsize=64)
def _probe_compiler_cached(
    resolved_str: str,
    stat_identity: tuple[int, int, int, int, int],
    pin_raw: str | None,
) -> bool:
    del stat_identity
    resolved = Path(resolved_str)
    # Fail closed on digest pin BEFORE invoking the binary at all.
    valid_pin, expected = _normalize_sha256_pin(pin_raw)
    if not valid_pin:
        return False
    if expected is not None:
        actual = sha256_file(resolved)
        if actual is None or not hmac.compare_digest(actual, expected):
            return False
    try:
        probe = subprocess.run(
            [resolved_str, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if probe.returncode != 0:
        return False
    text = (probe.stdout or b"").decode("utf-8", errors="replace")
    if _VALIDATOR_MARKER_RE.search(text):
        return False
    return bool(_COMPILER_SUBCOMMAND_RE.search(text))


def probe_language_compiler_cli(
    path: str | Path, *, env: Mapping[str, str] | None = None,
) -> bool:
    """Verify pin (if set) and capability-probe a candidate mncs language CLI."""
    active_env = os.environ if env is None else env
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
        info = resolved.stat()
    except OSError:
        return False
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return False
    stat_identity = (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    return _probe_compiler_cached(
        str(resolved),
        stat_identity,
        active_env.get("MNCS_BIN_SHA256"),
    )


def verify_mncs_binary(
    candidate: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    probe: bool = True,
) -> Path | None:
    """Resolve and verify a candidate mncs language compiler executable."""
    active_env = os.environ if env is None else env
    try:
        resolved = Path(candidate).expanduser().resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return None
    if not verify_mncs_binary_pin(resolved, env=active_env):
        return None
    if probe and not probe_language_compiler_cli(resolved, env=active_env):
        return None
    return resolved


def select_checkout_mncs_binary(
    checkout: str | Path,
    *,
    require_embed: bool = False,
    allow_symlinks: bool = False,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Select and verify target/{release,debug}/mncs from a language checkout."""
    active_env = os.environ if env is None else env
    raw_checkout = Path(checkout)
    if not allow_symlinks and raw_checkout.is_symlink():
        return None
    try:
        resolved_checkout = raw_checkout.resolve(strict=True)
    except OSError:
        return None
    if not resolved_checkout.is_dir():
        return None
    for candidate in (
        resolved_checkout / "target" / "release" / "mncs",
        resolved_checkout / "target" / "debug" / "mncs",
    ):
        if not candidate.is_file():
            continue
        if not allow_symlinks and candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve(strict=True)
            resolved.relative_to(resolved_checkout)
        except (OSError, ValueError):
            continue
        if require_embed:
            embed = resolved.parent / "libmncs_embed.so"
            if not embed.is_file() or (not allow_symlinks and embed.is_symlink()):
                continue
            try:
                embed.resolve(strict=True).relative_to(resolved_checkout)
            except (OSError, ValueError):
                continue
        verified = verify_mncs_binary(resolved, env=active_env, probe=True)
        if verified is not None:
            return verified
    return None


def find_mncs_binary_on_path(
    *,
    names: tuple[str, ...] = ("mncs-language", "mncs"),
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Search absolute PATH directories for a verified language compiler CLI."""
    active_env = os.environ if env is None else env
    raw_path = active_env.get("PATH", "")
    directories = [
        entry for entry in raw_path.split(os.pathsep)
        if entry and os.path.isabs(entry)
    ]
    seen: set[Path] = set()
    for name in names:
        for directory in directories:
            located = shutil.which(name, path=directory)
            if not located:
                continue
            try:
                resolved = Path(located).resolve(strict=True)
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            verified = verify_mncs_binary(resolved, env=active_env, probe=True)
            if verified is not None:
                return verified
    return None


def find_mncs_binary(
    session=None,
    *,
    allow_path: bool = False,
    check_legacy_env: bool = False,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Locate and verify the mncs language compiler CLI.

    Precedence:
      1. Explicit override: MNCS_BIN (and MNCS_BINARY when check_legacy_env).
         An explicit override fails closed if it fails pin or capability checks.
      2. Session toolchain binding (snapshot['toolchain']['binary'] / checkout).
      3. PATH search (when allow_path=True), preferring mncs-language over mncs
         and rejecting colliding Standard validator binaries via capability probe.
    """
    active_env = os.environ if env is None else env
    override = (active_env.get("MNCS_BIN") or "").strip()
    if not override and check_legacy_env:
        override = (active_env.get("MNCS_BINARY") or "").strip()
    if override:
        has_sep = os.sep in override or (
            os.altsep is not None and os.altsep in override
        )
        if not has_sep and not Path(override).is_file():
            if override in ("mncs", "mncs-language"):
                names = ("mncs-language", "mncs") if override == "mncs" else ("mncs-language",)
                found = find_mncs_binary_on_path(names=names, env=active_env)
                return str(found) if found is not None else None
            located = shutil.which(override, path=active_env.get("PATH", ""))
            if not located:
                return None
            verified = verify_mncs_binary(located, env=active_env, probe=True)
            return str(verified) if verified is not None else None
        verified = verify_mncs_binary(override, env=active_env, probe=True)
        return str(verified) if verified is not None else None

    if session is not None:
        try:
            toolchain = session.snapshot.get("toolchain") or {}
        except AttributeError:
            toolchain = {}
        if isinstance(toolchain, dict):
            binary = toolchain.get("binary")
            if isinstance(binary, str) and binary:
                verified = verify_mncs_binary(binary, env=active_env, probe=True)
                if verified is not None:
                    return str(verified)
            checkout = toolchain.get("checkout")
            if isinstance(checkout, str) and checkout:
                selected = select_checkout_mncs_binary(checkout, env=active_env)
                if selected is not None:
                    return str(selected)

    if allow_path:
        found = find_mncs_binary_on_path(env=active_env)
        if found is not None:
            return str(found)
    return None


def language_library_for(binary: str, session=None) -> Path | None:
    explicit = os.environ.get("MNCS_STDLIB_ROOT")
    if explicit is not None:
        candidate = Path(explicit).expanduser().resolve() / "library" if explicit.strip() else None
        return candidate if candidate and candidate.is_dir() else None
    explicit_library = os.environ.get("MNCS_LIBRARY_ROOT")
    if explicit_library is not None:
        candidate = Path(explicit_library).expanduser().resolve() if explicit_library.strip() else None
        return candidate if candidate and candidate.is_dir() else None
    selected = getattr(session, "snapshot", {}).get("selected_checkouts", {})
    root = getattr(session, "snapshot", {}).get("workspace", {}).get("root", "")
    if isinstance(selected, dict) and "mncs-stdlib" in selected:
        path = Path(str(selected["mncs-stdlib"].get("path", "")))
        candidate = (path if path.is_absolute() else Path(root) / path) / "library"
        return candidate if candidate.is_dir() else None
    language = selected.get("mncs-language", {}) if isinstance(selected, dict) else {}
    path = language.get("path")
    if path:
        checkout = Path(path)
        checkout = checkout if checkout.is_absolute() else Path(root) / checkout
    else:
        try:
            checkout = Path(binary).resolve().parents[2]
        except IndexError:
            return None
    sibling = checkout.parent / "mncs-stdlib" / "library"
    if sibling.is_dir():
        return sibling
    legacy = checkout / "library"
    return legacy if legacy.is_dir() else None


def selected_stdlib_root(workspace_root: Path, checkout: dict) -> Path:
    """Validate provider addressing; module identity remains stdlib-owned."""
    value = checkout.get("path")
    if not isinstance(value, str) or not value:
        raise ValueError("selected mncs-stdlib checkout has no provider-owned path")
    root = Path(value)
    root = (root if root.is_absolute() else workspace_root / root).resolve()
    if not root.is_relative_to(workspace_root.resolve()) or not (root / "library").is_dir():
        raise ValueError("selected mncs-stdlib library is unavailable inside its workspace")
    return root
