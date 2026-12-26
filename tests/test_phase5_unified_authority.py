"""Phase V-B & V-D.1 tests: unified relational authority, alias canonicalization,
unified capability_preflight / invoke --dry-run, relative-pointer worktree
auto-retirement, and Git-independent project claims.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

from mncs_env import authority, claims, identity, relational, retire
from mncs_env.sessions import Session, resolve_environment
from mncs_env.session_store import FileSessionStore


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(path: Path, *, manifest_repo: str | None = None) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    _git(path, "config", "user.name", "Phase5 Test")
    _git(path, "config", "user.email", "phase5@example.invalid")
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    if manifest_repo is not None:
        (path / ".mncs").mkdir(exist_ok=True)
        (path / ".mncs" / "project.json").write_text(
            json.dumps({"repository": manifest_repo}) + "\n", encoding="utf-8"
        )
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "initial")


def test_canonical_repository_alias_matching_across_authority_claims_and_retire(tmp_path: Path) -> None:
    repo_dir = tmp_path / "MNCS-Commons"
    _init_git_repo(repo_dir, manifest_repo="mncs-commons")
    assert identity.canonical_repository_name(repo_dir) == "mncs-commons"

    # Authority recognizes `mncs-commons` writable scope when target is `MNCS-Commons`
    ctx = {
        "subject": "agent:tester",
        "writable": ["mncs-commons"],
        "protected_repositories": [],
        "claim_holders": {},
        "claim_fences": [],
    }
    verdict = relational.evaluate_authority(
        ctx,
        action="write",
        target="MNCS-Commons",
        session_id="ses_a",
        repo_facts={"MNCS-Commons": {"clean": True, "main_branch": True, "path": str(repo_dir)}},
    )
    assert verdict["verdict"] == "allow"

    # Claims conflict across casing aliases (`MNCS-Commons` vs `mncs-commons`)
    s1 = claims.normalize_scope({"kind": "repository"}, "MNCS-Commons")
    s2 = claims.normalize_scope({"kind": "repository"}, "mncs-commons")
    assert claims.scopes_conflict(s1, s2) is not None

    # retire.py sees live claims filed under `mncs-commons` when inspecting `MNCS-Commons`!
    _git(repo_dir, "checkout", "-b", "feat/merged")
    _git(repo_dir, "checkout", "main")
    live_claim = {
        "schema_version": claims.SCHEMA,
        "claim_id": "claim:mncs-commons",
        "repository": "mncs-commons",
        "session_id": "ses_other",
        "consumer_id": "other-agent",
        "status": "held",
        "version": 1,
        "expires_at": "2099-01-01T00:00:00+00:00",
        "scope": {"kind": "repository", "repository": "mncs-commons"},
    }
    assess = retire.branch_assessment(
        repo_dir, "feat/merged", canonical="main",
        claim_records=[live_claim], requesting_session="ses_me",
    )
    assert assess["retireable"] is False
    assert "live claims" in assess["reason"]


def test_authority_execute_absolute_target_and_project_delete_guard(tmp_path: Path) -> None:
    main_dir = tmp_path / "repo"
    wt_dir = tmp_path / "repo-wt"
    main_dir.mkdir()
    wt_dir.mkdir()
    ctx = {
        "subject": "agent:tester",
        "writable": ["repo"],
        "protected_repositories": [],
        "claim_holders": {},
        "claim_fences": [],
    }
    # Main is clean, alternate worktree is dirty -> `execute` on dirty worktree MUST NOT borrow clean main!
    repo_facts = {
        "repo": {
            "repository": "repo",
            "path": str(main_dir),
            "clean": True,
            "main_branch": True,
            "branch": "main",
            "checkout_identity": "chk-main",
            "git_common_directory_identity": "git-common:1",
            "manifest_identity": "man-1",
        },
        "repo@wt": {
            "repository": "repo",
            "path": str(wt_dir),
            "clean": False,
            "main_branch": True,
            "branch": "main",
            "checkout_identity": "chk-wt",
            "git_common_directory_identity": "git-common:1",
            "manifest_identity": "man-1",
        },
    }
    verdict = authority.evaluate(
        ctx,
        action="execute",
        target=str(wt_dir) + "/",
        session_id="ses_a",
        repo_facts=repo_facts,
        scope={
            "kind": "worktree",
            "repository": "repo",
            "checkout": str(wt_dir),
            "branch": "main",
            "checkout_identity": "chk-wt",
            "git_common_directory_identity": "git-common:1",
            "manifest_identity": "man-1",
        },
    )
    assert verdict["verdict"] == "defer"

    # Non-Git project `delete` reaches the project-delete guard and denies
    proj_dir = tmp_path / "local-proj"
    proj_dir.mkdir()
    proj_verdict = authority.evaluate(
        {**ctx, "writable": ["local-proj"]},
        action="delete",
        target=str(proj_dir),
        session_id="ses_a",
        repo_facts={
            "local-proj": {
                "repository": "local-proj",
                "path": str(proj_dir),
                "version_control": "none",
                "checkout_identity": "local-chk-1",
            }
        },
        scope={
            "kind": "project",
            "repository": "local-proj",
            "checkout": str(proj_dir),
            "version_control": "none",
        },
    )
    assert proj_verdict["verdict"] == "deny"
    assert "not supported for local projects" in proj_verdict["reason"]


def test_non_git_project_claim_supports_resource_identity_without_git(tmp_path: Path) -> None:
    proj = tmp_path / "alpine-pkg"
    proj.mkdir()
    pid = "proj_alpine_001"
    expected_res = identity.local_project_resource("alpine-pkg", pid)
    content_digest = "sha256:" + hashlib.sha256(b"tree").hexdigest()
    scope = claims.normalize_scope(
        {
            "kind": "project",
            "checkout": str(proj),
            "project_identity": pid,
            "resource_identity": expected_res,
            "content_digest": content_digest,
            "checkout_identity": "local-checkout:abc",
            "manifest_identity": "sha256:" + "1" * 64,
            "version_control": "none",
        },
        "alpine-pkg",
    )
    assert scope["kind"] == "project"
    assert scope["resource_identity"] == expected_res
    assert scope["git_common_directory_identity"] == expected_res


def test_unified_preflight_dry_run_and_clean_merged_worktree_auto_retirement(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    repo_dir = workspace / "demo-repo"
    _init_git_repo(repo_dir, manifest_repo="demo-repo")

    # Create two linked worktrees: one clean & merged, one dirty (must be preserved!)
    wt_clean = workspace / "demo-repo" / ".worktrees" / "clean-merged"
    wt_dirty = workspace / "demo-repo" / ".worktrees" / "dirty-wip"
    _git(repo_dir, "worktree", "add", "-b", "feat/clean", str(wt_clean), "main")
    _git(repo_dir, "worktree", "add", "-b", "feat/dirty", str(wt_dirty), "main")
    (wt_dirty / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")

    store = FileSessionStore(tmp_path / "state")
    env = resolve_environment(
        definition={
            "name": "phase5-test-env",
            "intent": {
                "goal": "test phase 5 unified authority",
                "repositories": ["demo-repo"],
            },
        },
        workspace_root=workspace,
        state_dir=tmp_path / "state",
        consumer_id="phase5-test",
        store=store,
        backend="file",
    )
    session = Session.create(
        state_dir=tmp_path / "state",
        environment=env,
        consumer_id="phase5-test",
        backend="file",
        store=store,
    )
    try:
        session.transition("resolving", "resolve")
        session.transition("ready", "ready")
        session.transition("active", "test start")
        # Register a read-only capability binding so we can test preflight == invoke --dry-run
        session.snapshot["bindings"] = [
            {
                "binding_id": "bind_echo",
                "capability": "demo-repo:echo",
                "provider": "demo-repo",
                "provider_root": str(repo_dir),
                "effects": ["read"],
                "address": shutil.which("true") or "/usr/bin/true",
                "availability": {"status": "available"},
            }
        ]
        session._save()

        events_before = len(session._log())
        dry = session.invoke("demo-repo:echo", [], dry_run=True)
        assert dry["dry_run"] is True
        assert dry["executed"] is False
        assert dry["authorizes_execution"] is False
        assert dry["admitted"] is True
        assert dry["status"] == "ok"
        assert len(session._log()) == events_before  # dry-run writes ZERO events!

        pre = session.capability_preflight("demo-repo:echo")
        assert pre["status"] == "requirements-observed"
        assert pre["admitted"] == dry["admitted"]
        assert pre["required_action"] == dry["required_action"]

        # Register both session-owned worktrees with relative .git pointers
        session.register_session_worktree(
            repository="demo-repo",
            repository_root=repo_dir,
            checkout=wt_clean,
            branch="feat/clean",
            ensure_relative_git_pointer=True,
        )
        session.register_session_worktree(
            repository="demo-repo",
            repository_root=repo_dir,
            checkout=wt_dirty,
            branch="feat/dirty",
            ensure_relative_git_pointer=True,
        )
        # Verify relative .git pointer written
        git_ptr = (wt_clean / ".git").read_text(encoding="utf-8").strip()
        assert git_ptr.startswith("gitdir: ..")

        completion = session.complete(outcome="success", summary="done")
        wt_report = completion["worktree_retirement"]
        assert len(wt_report["retired"]) == 1
        assert wt_report["retired"][0]["checkout"] == str(wt_clean.resolve())
        assert not wt_clean.exists()
        assert len(wt_report["retained"]) == 1
        assert wt_report["retained"][0]["checkout"] == str(wt_dirty.resolve())
        assert wt_dirty.exists()  # Dirty worktree strictly preserved!
        assert (wt_dirty / "wip.txt").read_text(encoding="utf-8") == "uncommitted work\n"
    finally:
        session.close()


def test_direct_git_publication_retires_only_original_session_checkout(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    repo = workspace / "demo-repo"
    _init_git_repo(repo, manifest_repo="demo-repo")
    remote = tmp_path / "origin.git"
    _git(repo, "init", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "origin", "main")
    state = tmp_path / "state"
    store = FileSessionStore(state)
    environment = resolve_environment(
        definition={"name": "publication", "intent": {
            "goal": "verify direct Git delivery", "repositories": ["demo-repo"]}},
        workspace_root=workspace, state_dir=state, consumer_id="agent",
        store=store, backend="file",
    )
    session = Session.create(
        state_dir=state, environment=environment, consumer_id="agent",
        store=store, backend="file", activate_on_entry=True,
    )
    try:
        owned = repo / ".worktrees" / "owned"
        replaced = repo / ".worktrees" / "replaced"
        for wt in (owned, replaced):
            branch = "feat/" + wt.name
            _git(repo, "worktree", "add", "-b", branch, str(wt), "main")
            registration = session.register_session_worktree(
                repository="demo-repo", repository_root=repo,
                checkout=wt, branch=branch, canonical_ref="origin/main",
            )
            assert registration["worktree_admin_identity"]

        # A new linked checkout occupies the same path and branch.
        _git(repo, "worktree", "remove", str(replaced))
        alternate = repo / ".worktrees" / "alternate"
        _git(repo, "worktree", "add", str(alternate), "feat/replaced")
        _git(repo, "worktree", "move", str(alternate), str(replaced))

        (owned / "published.txt").write_text("published\n")
        _git(owned, "add", "published.txt")
        _git(owned, "commit", "-m", "direct publication")
        published = _git(owned, "rev-parse", "HEAD")
        _git(repo, "merge", "--ff-only", "feat/owned")
        _git(repo, "push", "origin", "main")
        assert _git(repo, "rev-parse", "origin/main") == published

        report = session.complete(outcome="success")["worktree_retirement"]
        assert report["errors"] == []
        assert [row["checkout"] for row in report["retired"]] == [str(owned)]
        assert report["retired"][0]["branch_retired"] is True
        assert [row["checkout"] for row in report["retained"]] == [str(replaced)]
        assert not owned.exists() and replaced.exists()
        assert "feat/owned" not in retire.local_branches(repo)
        assert "feat/replaced" in retire.local_branches(repo)
    finally:
        session.close()
