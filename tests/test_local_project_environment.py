"""Explicit non-Git projects participate in the Environment lifecycle safely."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from mncs_env import capabilities, entry, sessions, workspace


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "mncs-env"


def _registered_project(parent: Path, name: str = "local-project") -> Path:
    project = parent / name
    (project / ".mncs").mkdir(parents=True)
    manifest = {
        "schema_version": "mncs-family.repository-manifest/v0alpha1",
        "repository": name,
        "revision": 1,
        "environment_registration": {
            "kind": "non-git-project",
            "identity": f"mncs.local-project:{name}",
        },
    }
    (project / ".mncs" / "project.json").write_text(
        json.dumps(manifest, sort_keys=True) + "\n", encoding="utf-8",
    )
    (project / "README.md").write_text("initial\n", encoding="utf-8")
    definition = {
        "name": f"{name}-environment",
        "working_checkout": "current",
        "workspace_scope": {"kind": "workspace", "repositories": [name]},
        "intent": {"goal": "verify registered non-Git Environment participation",
                   "repositories": [name]},
        "verification": {"enabled": False},
        "actions": {"enabled": False},
        "family": {"enabled": False},
    }
    (project / ".mncs" / "environment.json").write_text(
        json.dumps(definition, sort_keys=True) + "\n", encoding="utf-8",
    )
    return project


def _run_cli(state: Path, project: Path, *args: str,
             cwd: Path | None = None) -> tuple[int, dict]:
    env = dict(os.environ)
    for key in (
        "MNCS_ENV_PERSISTENCE_TRANSPORT", "MNCS_ENV_RPC_SOCKET",
        "MNCS_ENV_RPC_GRANT_FILE",
    ):
        env.pop(key, None)
    process = subprocess.run(
        [sys.executable, str(CLI), "--state-dir", str(state),
         "--persistence", "file", *args],
        cwd=cwd or project, capture_output=True, text=True, timeout=60, env=env,
    )
    output = process.stdout or process.stderr
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as error:
        raise AssertionError(f"Environment returned non-JSON output: {output[:1000]}") from error
    return process.returncode, payload


def test_registered_local_project_has_stable_identity_and_live_content_facts(tmp_path):
    project = _registered_project(tmp_path)
    definition_path = project / ".mncs" / "environment.json"
    definition, selected_path = entry.select_definition(definition_path, None)

    first_identity = entry.current_working_checkout(definition, selected_path)
    assert first_identity is not None
    assert first_identity["repository"] == project.name
    assert first_identity["version_control"] == "none"
    assert first_identity["project_identity"] == f"mncs.local-project:{project.name}"
    assert first_identity["content_digest"].startswith("sha256:")
    assert first_identity["branch"] is None
    assert first_identity["head"] is None

    discovered = workspace.discover_workspace(tmp_path, repositories=[project.name])
    record = discovered["repositories"][0]
    assert record["version_control"] == "none"
    assert record["dirty"] is None
    assert record["content_digest"] == first_identity["content_digest"]

    (project / "README.md").write_text("changed\n", encoding="utf-8")
    second_identity = entry.current_working_checkout(definition, selected_path)
    assert second_identity["project_identity"] == first_identity["project_identity"]
    assert second_identity["checkout_identity"] == first_identity["checkout_identity"]
    assert second_identity["content_digest"] != first_identity["content_digest"]


def test_unregistered_directory_is_not_admitted_as_a_local_project(tmp_path):
    ordinary = tmp_path / "ordinary"
    ordinary.mkdir()
    with pytest.raises(workspace.WorkspaceResolutionError) as error:
        workspace._selected_directories(tmp_path, ["ordinary"])
    assert error.value.diagnostics["code"] == "workspace-selected-checkout-unavailable"


def test_conflicting_local_registration_identities_are_rejected(tmp_path):
    first = _registered_project(tmp_path, "first-project")
    second = _registered_project(tmp_path, "second-project")
    second_manifest = json.loads((second / ".mncs" / "project.json").read_text())
    second_manifest["environment_registration"]["identity"] = (
        f"mncs.local-project:{first.name}"
    )
    (second / ".mncs" / "project.json").write_text(
        json.dumps(second_manifest, sort_keys=True) + "\n", encoding="utf-8",
    )
    with pytest.raises(workspace.WorkspaceResolutionError) as error:
        workspace._selected_directories(tmp_path, [first.name, second.name])
    assert error.value.diagnostics["code"] == "workspace-local-project-identity-conflict"


def test_local_project_cannot_be_selected_outside_the_authorized_workspace(tmp_path):
    project = _registered_project(tmp_path, "local-project")
    other_workspace = tmp_path / "other-workspace"
    other_workspace.mkdir()
    with pytest.raises(workspace.WorkspaceResolutionError) as error:
        workspace.verify_registered_local_project(
            project, workspace_root=other_workspace,
        )
    assert error.value.diagnostics["code"] == "local-project-boundary-escape"


def test_local_project_rejects_symlink_escape_and_bounds_nested_project(tmp_path):
    project = _registered_project(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")
    (project / "escape.txt").symlink_to(outside)
    with pytest.raises(workspace.WorkspaceResolutionError) as error:
        workspace.local_project_tree_facts(project)
    assert error.value.diagnostics["code"] == "local-project-symlink-escape"

    (project / "escape.txt").unlink()
    nested = _registered_project(project, "nested-project")
    before = workspace.local_project_tree_facts(project)
    (nested / "README.md").write_text("nested change\n", encoding="utf-8")
    after = workspace.local_project_tree_facts(project)
    assert before["content_digest"] == after["content_digest"]


def test_registered_local_project_file_read_rejects_symlink_paths_and_bounds_bytes(
    tmp_path,
):
    project = _registered_project(tmp_path)
    evidence = project / "evidence"
    evidence.mkdir()
    artifact = evidence / "receipt.json"
    artifact.write_text('{"ok":true}\n', encoding="utf-8")
    alias = evidence / "alias.json"
    alias.symlink_to("receipt.json")
    facts = workspace.verify_registered_local_project(
        project, workspace_root=tmp_path,
    )

    with pytest.raises(workspace.WorkspaceResolutionError) as error:
        workspace.read_registered_local_project_file(
            project, "evidence/alias.json",
        )
    assert error.value.diagnostics["code"] == "local-project-file-symlink"
    assert workspace.read_registered_local_project_file(
        project, "evidence/receipt.json", max_bytes=64,
    ) == b'{"ok":true}\n'
    with pytest.raises(workspace.WorkspaceResolutionError) as oversized:
        workspace.read_registered_local_project_file(
            project, "evidence/receipt.json", max_bytes=4,
        )
    assert oversized.value.diagnostics["code"] == "local-project-file-too-large"
    assert facts["project_identity"] == f"mncs.local-project:{project.name}"


def _campaign_reference(project: Path, path: str) -> dict[str, str]:
    facts = workspace.verify_registered_local_project(
        project, repository=project.name, workspace_root=project.parent,
    )
    raw = (project / path).read_bytes()
    return {
        "identity": "ev_local_project_receipt",
        "repository": project.name,
        "version_control": "none",
        "project_identity": facts["project_identity"],
        "content_digest": facts["content_digest"],
        "path": path,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def test_campaign_checkpoint_persists_registered_non_git_evidence_without_commit(
    tmp_path,
):
    project = _registered_project(tmp_path)
    (project / "evidence").mkdir()
    receipt = project / "evidence" / "receipt.json"
    receipt.write_text('{"status":"verified"}\n', encoding="utf-8")
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_campaign_evidence",
    )
    assert code == 0, entered
    reference = _campaign_reference(project, "evidence/receipt.json")

    code, checkpoint = _run_cli(
        state, project, "checkpoint", entered["session_id"],
        "--progress", "recorded registered non-Git campaign evidence",
        "--campaign-base-checkpoint", "none",
        "--campaign-evidence-json", json.dumps([reference]),
    )
    assert code == 0, checkpoint
    persisted = checkpoint["campaign_state"]["evidence_delta"][0]
    assert persisted == reference
    assert "commit" not in persisted

    code, campaign_state = _run_cli(
        state, project, "campaign-state", entered["session_id"],
    )
    assert code == 0, campaign_state
    assert campaign_state["evidence"] == [reference]


def test_campaign_checkpoint_rejects_changed_non_git_project_content(tmp_path):
    project = _registered_project(tmp_path)
    (project / "evidence").mkdir()
    receipt = project / "evidence" / "receipt.json"
    receipt.write_text('{"status":"before"}\n', encoding="utf-8")
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_changed_evidence",
    )
    assert code == 0, entered
    reference = _campaign_reference(project, "evidence/receipt.json")
    (project / "README.md").write_text("changed after selection\n", encoding="utf-8")

    code, rejected = _run_cli(
        state, project, "checkpoint", entered["session_id"],
        "--progress", "reject stale non-Git campaign evidence",
        "--campaign-base-checkpoint", "none",
        "--campaign-evidence-json", json.dumps([reference]),
    )
    assert code != 0
    assert "project-content-changed" in json.dumps(rejected)


def test_campaign_checkpoint_rejects_non_git_artifact_digest_mismatch(tmp_path):
    project = _registered_project(tmp_path)
    evidence = project / "evidence"
    evidence.mkdir()
    (evidence / "receipt.json").write_text(
        '{"status":"verified"}\n', encoding="utf-8",
    )
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_digest_mismatch",
    )
    assert code == 0, entered
    reference = _campaign_reference(project, "evidence/receipt.json")
    reference["sha256"] = "0" * 64

    code, rejected = _run_cli(
        state, project, "checkpoint", entered["session_id"],
        "--progress", "reject a mismatched non-Git artifact digest",
        "--campaign-base-checkpoint", "none",
        "--campaign-evidence-json", json.dumps([reference]),
    )
    assert code != 0
    assert "sha256-mismatch" in json.dumps(rejected)


def test_campaign_checkpoint_rejects_non_git_evidence_symlink_escape(tmp_path):
    project = _registered_project(tmp_path)
    evidence = project / "evidence"
    evidence.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"status":"outside"}\n', encoding="utf-8")
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_symlink_evidence",
    )
    assert code == 0, entered
    reference = {
        **_campaign_reference(project, "README.md"),
        "identity": "ev_local_project_escape",
        "path": "evidence/escape.json",
        "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
    }
    (evidence / "escape.json").symlink_to(outside)

    code, rejected = _run_cli(
        state, project, "checkpoint", entered["session_id"],
        "--progress", "reject non-Git campaign evidence symlink escape",
        "--campaign-base-checkpoint", "none",
        "--campaign-evidence-json", json.dumps([reference]),
    )
    assert code != 0
    assert "project-symlink-escape" in json.dumps(rejected)


def test_local_project_environment_claim_resume_projection_and_completion(tmp_path):
    project = _registered_project(tmp_path)
    state = tmp_path / "environment-state"
    code, entered = _run_cli(state, project, "enter", "--consumer", "local-agent",
                             "--campaign-id", "cmp_local_project_lifecycle")
    assert code == 0, entered
    session_id = entered["session_id"]

    code, inspected = _run_cli(state, project, "inspect", session_id)
    assert code == 0, inspected
    selected = inspected["selected_checkouts"][project.name]
    assert selected["version_control"] == "none"
    first_content_identity = selected["content_digest"]
    assert inspected["repo_facts"][project.name]["content_digest"] == first_content_identity
    first_facts = workspace.local_project_tree_facts(project)
    for field in (
        "content_file_count", "content_byte_count", "content_entry_count",
    ):
        assert selected[field] == first_facts[field]
        assert inspected["repo_facts"][project.name][field] == first_facts[field]

    code, claim = _run_cli(state, project, "claims", session_id, "--acquire", project.name,
                           "--reason", "coordinate local project work")
    assert code == 0, claim
    assert claim["scope"]["kind"] == "project"
    assert claim["scope"]["content_digest"] == first_content_identity

    code, checkpoint = _run_cli(state, project, "checkpoint", session_id, "--progress",
                                "registered local project entered and claimed")
    assert code == 0, checkpoint

    (project / "README.md").write_text("updated during the campaign\n", encoding="utf-8")
    code, resumed = _run_cli(state, project, "resume", session_id, "--revalidate")
    assert code == 0, resumed
    assert resumed["session_id"] == session_id
    code, refreshed = _run_cli(state, project, "inspect", session_id)
    assert code == 0, refreshed
    updated = refreshed["selected_checkouts"][project.name]
    assert updated["project_identity"] == selected["project_identity"]
    assert updated["content_digest"] != first_content_identity
    assert refreshed["repo_facts"][project.name]["content_digest"] == updated["content_digest"]
    updated_facts = workspace.local_project_tree_facts(project)
    for field in (
        "content_file_count", "content_byte_count", "content_entry_count",
    ):
        assert updated[field] == updated_facts[field]
        assert refreshed["repo_facts"][project.name][field] == updated_facts[field]
    assert refreshed["checkpoints"]

    code, refreshed_claim = _run_cli(
        state, project, "claims", session_id, "--acquire", project.name,
        "--reason", "refresh local project content lease",
    )
    assert code == 0, refreshed_claim
    assert refreshed_claim["scope"]["content_digest"] == updated["content_digest"]

    code, complete = _run_cli(state, project, "complete", session_id, "--outcome",
                              "verified", "--summary", "non-Git Environment lifecycle verified")
    assert code == 0, complete
    assert complete["outcome"] == "verified"
    code, terminal = _run_cli(state, project, "inspect", session_id)
    assert code == 0, terminal
    assert terminal["lifecycle"] == "completed"


def test_competing_sessions_cannot_claim_the_same_local_project(tmp_path):
    project = _registered_project(tmp_path)
    state = tmp_path / "environment-state"
    first_code, first = _run_cli(
        state, project, "enter", "--consumer", "agent-one",
        "--campaign-id", "cmp_local_project_claim_one",
    )
    second_code, second = _run_cli(
        state, project, "enter", "--consumer", "agent-two",
        "--campaign-id", "cmp_local_project_claim_two",
    )
    assert first_code == 0, first
    assert second_code == 0, second
    first_code, first_claim = _run_cli(
        state, project, "claims", first["session_id"], "--acquire", project.name,
        "--reason", "own the local project for this session",
    )
    assert first_code == 0, first_claim
    second_code, second_claim = _run_cli(
        state, project, "claims", second["session_id"], "--acquire", project.name,
        "--reason", "attempt a concurrent local project claim",
    )
    assert second_code != 0, second_claim


def test_renamed_local_project_is_marked_missing_and_cannot_be_claimed(tmp_path):
    project = _registered_project(tmp_path)
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_rename",
    )
    assert code == 0, entered
    renamed = tmp_path / "renamed-project"
    project.rename(renamed)

    code, resumed = _run_cli(
        state, renamed, "resume", entered["session_id"], "--revalidate", cwd=tmp_path,
    )
    assert code == 0, resumed
    code, inspected = _run_cli(
        state, renamed, "inspect", entered["session_id"], cwd=tmp_path,
    )
    assert code == 0, inspected
    selected = inspected["selected_checkouts"][project.name]
    assert selected["missing"] is True
    code, claim = _run_cli(
        state, renamed, "claims", entered["session_id"], "--acquire", project.name,
        "--reason", "must reject the stale pre-rename checkout", cwd=tmp_path,
    )
    assert code != 0, claim


def test_missing_local_project_fails_closed_during_resume(tmp_path):
    project = _registered_project(tmp_path)
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_missing",
    )
    assert code == 0, entered
    shutil.rmtree(project)
    code, resumed = _run_cli(
        state, tmp_path, "resume", entered["session_id"], "--revalidate",
    )
    assert code != 0, resumed
    assert resumed["diagnostics"]["code"] == "workspace-scan-incomplete"


def test_local_content_change_during_session_blocks_provider_execution(tmp_path):
    project = _registered_project(tmp_path)
    (project / "provider.py").write_text("print('provider ran')\n", encoding="utf-8")
    contracts = {
        "repository_id": project.name,
        "provides": [{
            "contract_identity": "fixture.inspect/1",
            "contract_revision": "1",
            "invocation": {"kind": "python", "path": "provider.py"},
            "effects": ["read"],
        }],
    }
    (project / "family-semantic-contracts-v1.json").write_text(
        json.dumps(contracts), encoding="utf-8",
    )
    state = tmp_path / "environment-state"
    code, entered = _run_cli(
        state, project, "enter", "--consumer", "local-agent",
        "--campaign-id", "cmp_local_project_stale_provider",
    )
    assert code == 0, entered
    session = sessions.Session.open(
        state_dir=state, session_id=entered["session_id"], backend="file",
    )
    try:
        original_digest = session.snapshot["selected_checkouts"][project.name][
            "content_digest"
        ]

        def mutate_during_execution(*_args, **_kwargs):
            (project / "README.md").write_text(
                "changed while the provider was running\n", encoding="utf-8",
            )
            return {"status": "ok", "returncode": 0,
                    "stdout": "provider completed", "stderr": "", "truncated": False}

        with mock.patch.object(
            capabilities, "invoke", side_effect=mutate_during_execution,
        ) as invoke:
            result = session.invoke("fixture.inspect/1", [])
        invoke.assert_called_once()
        assert result["status"] == "stale-provider-source"
        assert result["provider_status"] == "ok"
        assert result["provider_source_change"]["status"] == "changed-during-invocation"
        assert result["provider_source_change"]["content_digest_before"] == original_digest
        assert result["provider_source_change"]["content_digest_after"] != original_digest
        assert session.snapshot["selected_checkouts"][project.name][
            "content_digest"
        ] == result["provider_source_change"]["content_digest_after"]
        assert any(
            event["type"] == "capability.changed"
            and event.get("payload", {}).get("change_basis")
            == "provider-source-changed-during-invocation"
            for event in session._log()
        )
    finally:
        session.close()


def test_capability_applicability_reports_git_requirement_on_local_project(tmp_path):
    project = _registered_project(tmp_path)
    (project / "provider.py").write_text("print('ok')\n", encoding="utf-8")
    contracts = {
        "repository_id": project.name,
        "provides": [{
            "contract_identity": "fixture.inspect/1",
            "contract_revision": "1",
            "invocation": {"kind": "python", "path": "provider.py"},
            "effects": ["read"],
        }, {
            "contract_identity": "fixture.git-push/1",
            "contract_revision": "1",
            "invocation": {"kind": "python", "path": "provider.py"},
            "effects": ["publish"],
            "requires_git": True,
        }],
    }
    (project / "family-semantic-contracts-v1.json").write_text(
        json.dumps(contracts), encoding="utf-8",
    )
    facts = workspace.inspect_repo(project, _refresh=True).record()
    selected = {"fixture-local": {
        "path": str(project), "version_control": "none",
        "project_identity": facts["project_identity"],
        "content_digest": facts["content_digest"],
        "checkout_identity": workspace.repository_checkout_identity(
            tmp_path, project.name, project,
        )["checkout_identity"],
        "git_common_directory_identity": workspace.repository_checkout_identity(
            tmp_path, project.name, project,
        )["git_common_directory_identity"],
    }}
    bindings = capabilities.discover_capabilities(
        tmp_path, repository_roots={project.name: project}, checkout_facts=selected,
    )
    by_capability = {binding["capability"]: binding for binding in bindings}
    supported = by_capability["fixture.inspect/1"]
    git_only = by_capability["fixture.git-push/1"]
    assert supported["applicability"]["status"] == "applicable"
    assert git_only["applicability"]["status"] == "inapplicable"
    assert capabilities.probe_availability(git_only)["availability"]["code"] == "provider-inapplicable"


def test_claim_identity_without_git_field(tmp_path):
    from mncs_env import claims
    project = _registered_project(tmp_path)
    definition, path = entry.select_definition(project / ".mncs" / "environment.json", None)
    facts = entry.current_working_checkout(definition, path)
    scope = dict(facts, kind="project", checkout=str(project))
    legacy = claims.normalize_scope(scope, project.name)
    del scope["git_common_directory_identity"]
    current = claims.normalize_scope(scope, project.name)
    assert current == legacy
    assert claims.claim_identity(project.name, current) == claims.claim_identity(project.name, legacy)
    with pytest.raises(ValueError):
        claims.normalize_scope(dict(scope, git_common_directory_identity="foreign"), project.name)
