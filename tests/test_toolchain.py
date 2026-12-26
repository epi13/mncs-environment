"""Toolchain identity, digest-pinning, stdlib selection, and standalone CLI tests."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from mncs_env import entry as entry_module
from mncs_env import family as family_module
from mncs_env import governance as governance_module
from mncs_env import retry as retry_module
from mncs_env import sessions as sessions_module
from mncs_env import toolchain as toolchain_module
from mncs_env.session_store import (
    _session_store_provider,
    store_provider_from_environment,
    write_session_store_provider,
)
from mncs_env.store_backend import _selected_store_runtime
from mncs_env.toolchain import selected_stdlib_root

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "mncs-env"

VALIDATOR_STUB = """\
#!/bin/sh
cat <<'EOF'
usage: mncs [-h] {init,validate,validate-bundle,certify,validate-placement,bundle,challenge,replay,doctor,status} ...

MNCS offline validator and family bootstrap

positional arguments:
  validate-placement  validate experimental execution-placement evidence without executing it
  bundle              create or verify an experimental immutable execution bundle
EOF
exit 0
"""

COMPILER_STUB_TEMPLATE = """\
#!/bin/sh
{marker_line}
cat <<'EOF'
MNCS language research tools

Usage:
  mncs test <program.mncs>
  mncs call <program.mncs> --module MODULE --function FUNCTION --args FILE
  mncs compile <program.json|program.mncs> [--output-dir DIR]
  mncs experiment run <program.mncs> --backend BACKEND --corpus CORPUS
EOF
exit 0
"""


def _write_executable(path: Path, script: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_compiler_stub(path: Path, marker: Path | None = None) -> tuple[Path, str]:
    marker_line = f'printf "ran\\n" >> "{marker}"' if marker is not None else ""
    _write_executable(path, COMPILER_STUB_TEMPLATE.format(marker_line=marker_line))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, digest


def _git(repo: Path, *argv: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), *argv],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _git_init(repo: Path) -> None:
    for argv in (
        ["init", "-q", "-b", "main"],
        ["add", "."],
        [
            "-c",
            "user.name=Toolchain Identity Test",
            "-c",
            "user.email=toolchain-test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        _git(repo, *argv)


def test_selected_stdlib_survives_fresh_store_open(tmp_path, monkeypatch):
    store = tmp_path / "mncs-store"
    package = store / "python" / "mncs_store"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    language = tmp_path / "mncs-language"
    binary = language / "target" / "release" / "mncs"
    binary.parent.mkdir(parents=True)
    binary.touch()
    embed = binary.parent / "libmncs_embed.so"
    embed.touch()
    stdlib = tmp_path / "mncs-stdlib" / ".worktrees" / "selected"
    (stdlib / "library").mkdir(parents=True)
    facts = {
        "workspace": {"root": str(tmp_path)},
        "selected_checkouts": {
            "mncs-store": {"path": str(store), "head": "store-rev"},
            "mncs-language": {"path": str(language), "head": "language-rev"},
            "mncs-stdlib": {"path": str(stdlib), "head": "stdlib-rev"},
        },
        "toolchain": {
            "checkout": str(language),
            "revision": "language-rev",
            "binary": str(binary),
            "status": "available",
        },
    }
    binding = store_provider_from_environment(facts)
    write_session_store_provider(tmp_path / "state", "session", binding)
    reopened = _session_store_provider(tmp_path / "state", "session")
    assert reopened["runtime_environment"]["MNCS_STDLIB_ROOT"] == str(stdlib)
    monkeypatch.setenv("MNCS_STDLIB_ROOT", "/foreign/provider")
    with _selected_store_runtime(reopened["runtime_environment"]):
        assert os.environ["MNCS_STDLIB_ROOT"] == str(stdlib)
    assert os.environ["MNCS_STDLIB_ROOT"] == "/foreign/provider"
    runtime_without_stdlib = dict(reopened["runtime_environment"])
    runtime_without_stdlib.pop("MNCS_STDLIB_ROOT")
    with _selected_store_runtime(runtime_without_stdlib):
        assert "MNCS_STDLIB_ROOT" not in os.environ
    assert os.environ["MNCS_STDLIB_ROOT"] == "/foreign/provider"


def test_selected_stdlib_cannot_escape_or_fall_back(tmp_path):
    with pytest.raises(ValueError, match="unavailable inside"):
        selected_stdlib_root(tmp_path, {"path": str(tmp_path.parent)})
    with pytest.raises(ValueError, match="unavailable inside"):
        selected_stdlib_root(tmp_path, {"path": "missing"})


def test_colliding_validator_on_path_rejected_for_genuine_language_binary(tmp_path, monkeypatch):
    validator_dir = tmp_path / "validator-bin"
    lang_dir = tmp_path / "lang-bin"
    validator = _write_executable(validator_dir / "mncs", VALIDATOR_STUB)
    language, _ = _make_compiler_stub(lang_dir / "mncs-language")

    # Validator appears BEFORE language binary on PATH, and mentions "experimental".
    path_value = os.pathsep.join([str(validator_dir), str(lang_dir), "/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", path_value)
    monkeypatch.delenv("MNCS_BIN", raising=False)
    monkeypatch.delenv("MNCS_BINARY", raising=False)
    monkeypatch.delenv("MNCS_BIN_SHA256", raising=False)

    assert not toolchain_module.probe_language_compiler_cli(validator)
    assert toolchain_module.probe_language_compiler_cli(language)

    # retry.find_mncs_binary skips the colliding validator and finds mncs-language.
    assert retry_module.find_mncs_binary() == str(language.resolve())

    # Even when only a genuine `mncs` binary appears after the validator on PATH.
    language.unlink()
    language_bare, _ = _make_compiler_stub(lang_dir / "mncs")
    assert retry_module.find_mncs_binary() == str(language_bare.resolve())

    # If ONLY the validator is on PATH, resolution fails closed (returns None).
    language_bare.unlink()
    assert retry_module.find_mncs_binary() is None

    # Explicit MNCS_BIN pointing to validator fails closed in family and retry.
    monkeypatch.setenv("MNCS_BIN", str(validator))
    assert family_module.find_mncs_binary() is None
    assert retry_module.find_mncs_binary() is None

    # retry honors MNCS_BIN first, then falls back to MNCS_BINARY.
    lang_a, _ = _make_compiler_stub(tmp_path / "override-a" / "mncs")
    lang_b, _ = _make_compiler_stub(tmp_path / "override-b" / "mncs")
    monkeypatch.setenv("MNCS_BIN", str(lang_a))
    monkeypatch.setenv("MNCS_BINARY", str(lang_b))
    assert retry_module.find_mncs_binary() == str(lang_a.resolve())
    assert family_module.find_mncs_binary() == str(lang_a.resolve())

    monkeypatch.delenv("MNCS_BIN", raising=False)
    assert retry_module.find_mncs_binary() == str(lang_b.resolve())


def test_language_toolchain_selection_and_store_binding_reject_validator(tmp_path, monkeypatch):
    monkeypatch.delenv("MNCS_BIN_SHA256", raising=False)
    root = tmp_path / "workspace"
    store = root / "mncs-store"
    (store / "python" / "mncs_store").mkdir(parents=True)
    (store / "python" / "mncs_store" / "__init__.py").write_text("", encoding="utf-8")

    language = root / "mncs-language"
    language.mkdir(parents=True)
    (language / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    # Place a colliding validator at release and nothing at debug -> rejected.
    release_bin = _write_executable(language / "target" / "release" / "mncs", VALIDATOR_STUB)
    (release_bin.parent / "libmncs_embed.so").write_bytes(b"embed")

    selected_checkouts = {"mncs-language": {"path": str(language), "head": "rev-1"}}
    tc = sessions_module._language_toolchain_selection(selected_checkouts, workspace_root=root)
    assert tc is not None
    assert tc["status"] == "unavailable"
    assert tc["binary"] is None

    definition = {
        "workspace_scope": {
            "kind": "workspace",
            "repositories": ["mncs-store", "mncs-language"],
        }
    }
    with pytest.raises(entry_module.EntryError) as exc:
        entry_module._selected_store_binding(root, definition)
    assert exc.value.diagnostics["code"] == "store-runtime-unavailable"

    # Place a genuine compiler + embed library at debug -> selected cleanly.
    debug_bin, _ = _make_compiler_stub(language / "target" / "debug" / "mncs")
    (debug_bin.parent / "libmncs_embed.so").write_bytes(b"embed")
    tc_ok = sessions_module._language_toolchain_selection(selected_checkouts, workspace_root=root)
    assert tc_ok["status"] == "available"
    assert tc_ok["binary"] == str(debug_bin.resolve())

    pkg, runtime = entry_module._selected_store_binding(root, definition)
    assert pkg == store / "python"
    assert runtime["MNCS_BIN"] == str(debug_bin.resolve())


def test_mncs_bin_sha256_pin_fails_closed_before_execution(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    store = root / "mncs-store"
    (store / "python" / "mncs_store").mkdir(parents=True)
    (store / "python" / "mncs_store" / "__init__.py").write_text("", encoding="utf-8")

    language = root / "mncs-language"
    language.mkdir(parents=True)
    (language / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")

    marker = tmp_path / "executed.marker"
    binary, real_sha = _make_compiler_stub(language / "target" / "release" / "mncs", marker=marker)
    embed = binary.parent / "libmncs_embed.so"
    embed.write_bytes(b"embed")

    # Wrong 64-hex pin -> MUST fail closed BEFORE executing binary (even for --help).
    wrong_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]
    monkeypatch.setenv("MNCS_BIN_SHA256", wrong_sha)
    monkeypatch.setenv("MNCS_BIN", str(binary))
    monkeypatch.setenv("PATH", f"{binary.parent}:/usr/bin:/bin")

    session = SimpleNamespace(
        snapshot={
            "workspace": {"root": str(root)},
            "selected_checkouts": {
                "mncs-store": {"path": str(store), "head": "store-rev"},
                "mncs-language": {"path": str(language), "head": "lang-rev"},
            },
            "toolchain": {
                "repository": "mncs-language",
                "checkout": str(language),
                "revision": "lang-rev",
                "binary": str(binary),
                "status": "available",
            },
        }
    )

    assert toolchain_module.verify_mncs_binary(binary) is None
    assert family_module.find_mncs_binary(session) is None
    assert retry_module.find_mncs_binary(session) is None
    tc = sessions_module._language_toolchain_selection(
        session.snapshot["selected_checkouts"], workspace_root=root
    )
    assert tc["status"] == "unavailable"
    assert tc["binary"] is None

    definition = {
        "workspace_scope": {
            "kind": "workspace",
            "repositories": ["mncs-store", "mncs-language"],
        }
    }
    with pytest.raises(entry_module.EntryError) as exc:
        entry_module._selected_store_binding(root, definition)
    assert exc.value.diagnostics["code"] == "store-runtime-unavailable"

    with pytest.raises(ValueError, match="MNCS_BIN_SHA256"):
        store_provider_from_environment(session.snapshot)

    # Malformed/empty pin also fails closed without executing.
    monkeypatch.setenv("MNCS_BIN_SHA256", "not-a-valid-sha256")
    assert toolchain_module.verify_mncs_binary(binary) is None
    monkeypatch.setenv("MNCS_BIN_SHA256", "")
    assert toolchain_module.verify_mncs_binary(binary) is None

    # Crucially, the candidate binary was NEVER executed at all while pinned digest mismatched.
    assert not marker.exists()

    # Matching pin (both raw hex and sha256:-prefixed) succeeds.
    for pin_value in (real_sha, f"sha256:{real_sha.upper()}"):
        monkeypatch.setenv("MNCS_BIN_SHA256", pin_value)
        assert toolchain_module.verify_mncs_binary(binary) == binary.resolve()
        assert family_module.find_mncs_binary(session) == str(binary.resolve())
        assert retry_module.find_mncs_binary(session) == str(binary.resolve())
        tc_ok = sessions_module._language_toolchain_selection(
            session.snapshot["selected_checkouts"], workspace_root=root
        )
        assert tc_ok["status"] == "available"
        assert tc_ok["binary"] == str(binary.resolve())
        _, runtime = entry_module._selected_store_binding(root, definition)
        assert runtime["MNCS_BIN"] == str(binary.resolve())
        binding = store_provider_from_environment(session.snapshot)
        assert binding["runtime_environment"]["MNCS_BIN"] == str(binary.resolve())

    assert marker.exists()


def test_standalone_minimal_env_relocated_and_worktree_readonly_intent(tmp_path):
    # Create a relocated project workspace outside the sibling family tree.
    workspace = tmp_path / "relocated-workspace"
    project = workspace / "sample-project"
    (project / ".mncs").mkdir(parents=True)
    (project / "README.md").write_text("sample\n", encoding="utf-8")
    (project / ".mncs" / "project.json").write_text(
        json.dumps(
            {
                "schema_version": "mncs-family.repository-manifest/v0alpha1",
                "repository": "sample-project",
                "contracts": {"provides": []},
            }
        ),
        encoding="utf-8",
    )
    (project / ".mncs" / "environment.json").write_text(
        json.dumps(
            {
                "name": "sample-readonly",
                "working_checkout": "current",
                "workspace_scope": {
                    "kind": "workspace",
                    "repositories": ["sample-project"],
                },
                "verification": {"enabled": False},
                "intent": {
                    "goal": "read-only inspection of sample project",
                    "protected_repositories": ["sample-project"],
                    "repositories": [],
                },
            }
        ),
        encoding="utf-8",
    )
    _git_init(project)

    # Also create an isolated linked worktree for the relocated project.
    worktree = project / ".worktrees" / "ro-probe"
    _git(project, "worktree", "add", "-b", "ro-probe", str(worktree), "main")

    state_dir = tmp_path / "state"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    # Minimal noninteractive service environment: env -i PATH=... and python3 -I
    # (no HOME, no PYTHONPATH, no user site-packages, no shell config).
    minimal_env = {"PATH": "/usr/bin:/bin"}

    def run_standalone(cwd: Path, *argv: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                str(CLI),
                "--state-dir",
                str(state_dir),
                "--persistence",
                "file",
                *argv,
            ],
            cwd=str(cwd),
            env=minimal_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {"stderr": proc.stderr}
        return proc.returncode, payload

    # 1. Resolve from an unrelated directory targeting the relocated project definition.
    rc, resolved = run_standalone(
        elsewhere,
        "resolve",
        "--definition",
        str(project / ".mncs" / "environment.json"),
    )
    assert rc == 0, resolved
    authority = resolved.get("authority") or {}
    assert authority.get("writable_repositories", []) == []

    # 2. Enter the relocated project and confirm read-only intent never gains write access.
    rc, entered = run_standalone(project, "enter", "--consumer", "minimal-service")
    assert rc == 0, entered
    session_id = entered["session_id"]

    rc, write_check = run_standalone(
        elsewhere,
        "authority",
        session_id,
        "--action",
        "write",
        "--target",
        "sample-project",
    )
    assert rc == 0, write_check
    assert write_check["evaluation"]["verdict"] == "deny", write_check["evaluation"]

    # 3. Enter from the isolated linked worktree under the same minimal env.
    rc, wt_entered = run_standalone(worktree, "enter", "--consumer", "worktree-service")
    assert rc == 0, wt_entered
    wt_session = wt_entered["session_id"]
    rc, wt_write = run_standalone(
        elsewhere,
        "authority",
        wt_session,
        "--action",
        "write",
        "--target",
        "sample-project",
    )
    assert rc == 0, wt_write
    assert wt_write["evaluation"]["verdict"] == "deny", wt_write["evaluation"]


def test_canonical_governance_fails_closed_when_rights_unavailable(monkeypatch):
    def missing_rights():
        raise ValueError("canonical governance requires mncs-rights-provenance, which is unavailable")

    monkeypatch.setattr(governance_module, "rights_governance_module", missing_rights)

    # Without canonical_governance config, authority evaluation stays a no-op.
    unconfigured = governance_module.evaluate_authority_action(
        None,
        actor="agent-1",
        action="write",
        repository="sample-project",
        scope={"kind": "repository"},
    )
    assert unconfigured["required"] is False
    assert unconfigured["allowed"] is True

    # With explicit canonical_governance config, absence of Rights fails closed.
    config = {"schema_version": governance_module.SCHEMA, "required_actions": ["write"]}
    denied = governance_module.evaluate_authority_action(
        config,
        actor="agent-1",
        action="write",
        repository="sample-project",
        scope={"kind": "repository"},
    )
    assert denied["required"] is True
    assert denied["allowed"] is False
    assert denied["verdict"] == "unknown"
