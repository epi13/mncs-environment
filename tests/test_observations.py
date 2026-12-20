"""Filesystem observation distinguishes source edits from Git stat-cache churn."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mncs_env import coherence, observations


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def test_status_index_refresh_is_not_repository_control_drift(tmp_path: Path) -> None:
    checkout = tmp_path / "app"
    checkout.mkdir()
    git(checkout, "init", "-q")
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.invalid")
    source = checkout / "source.mncs"
    source.write_text("first source\n")
    git(checkout, "add", "source.mncs")
    git(checkout, "commit", "-qm", "baseline")

    session = SimpleNamespace(
        state_dir=tmp_path / "state",
        session_id="ses_observation_fixture",
    )
    previous, events, _ = observations.observe_repository(session, checkout, None)
    assert events == []

    source.write_text("edited source\n")
    before_index = observations.stamp(checkout / ".git" / "index")
    git(checkout, "status", "--porcelain=v1", "--untracked-files=no")
    after_index = observations.stamp(checkout / ".git" / "index")
    assert before_index != after_index, "fixture must exercise Git's stat-cache rewrite"

    _, events, _ = observations.observe_repository(session, checkout, previous)
    assert [event["kind"] for event in events] == ["file.changed"]
    assert events[0]["path"] == "source.mncs"


def test_python_test_caches_are_not_semantic_repository_inputs(tmp_path: Path) -> None:
    checkout = tmp_path / "app"
    checkout.mkdir()
    git(checkout, "init", "-q")
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.invalid")
    source = checkout / "source.mncs"
    source.write_text("source\n")
    git(checkout, "add", "source.mncs")
    git(checkout, "commit", "-qm", "baseline")
    session = SimpleNamespace(
        state_dir=tmp_path / "state",
        session_id="ses_observation_cache_fixture",
    )
    previous, events, _ = observations.observe_repository(session, checkout, None)
    assert events == []

    (checkout / "tools" / "__pycache__").mkdir(parents=True)
    (checkout / "tools" / "__pycache__" / "module.cpython-314.pyc").write_bytes(b"cache")
    (checkout / ".pytest_cache" / "v" / "cache").mkdir(parents=True)
    (checkout / ".pytest_cache" / "v" / "cache" / "nodeids").write_text("[]")

    current, events, _ = observations.observe_repository(session, checkout, previous)
    catalogue = json.loads(Path(current["artifact"]).read_text())
    assert events == []
    assert "tools/__pycache__/module.cpython-314.pyc" not in catalogue["material"]["files"]
    assert ".pytest_cache/v/cache/nodeids" not in catalogue["material"]["files"]

    # A catalogue created by an older observer may already contain these
    # paths. Their cleanup is cache maintenance, not a semantic source edit.
    legacy = json.loads(Path(previous["artifact"]).read_text())
    cache_name = "tools/__pycache__/module.cpython-314.pyc"
    legacy["material"]["files"][cache_name] = observations.stamp(checkout / cache_name)
    for directory in ("tools", "tools/__pycache__"):
        legacy["material"]["directories"][directory] = observations.stamp(checkout / directory)
    legacy_ref = observations._catalogue(session, legacy)
    shutil.rmtree(checkout / "tools" / "__pycache__")
    shutil.rmtree(checkout / ".pytest_cache")
    _, events, _ = observations.observe_repository(session, checkout, legacy_ref)
    assert events == []


def test_registered_non_git_project_uses_content_identity_for_ambient_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = tmp_path / "local-project"
    (checkout / ".mncs").mkdir(parents=True)
    (checkout / ".mncs" / "project.json").write_text(json.dumps({
        "schema_version": "mncs-family.repository-manifest/v0alpha1",
        "repository": "local-project",
        "revision": 1,
        "environment_registration": {
            "kind": "non-git-project",
            "identity": "mncs.local-project:local-project",
        },
    }) + "\n", encoding="utf-8")
    source = checkout / "source.mncs"
    source.write_text("first", encoding="utf-8")
    session = SimpleNamespace(
        state_dir=tmp_path / "state",
        session_id="ses_local_project_observation",
        snapshot={"workspace": {"root": str(tmp_path)}, "selected_checkouts": {
            "local-project": {"path": str(checkout)},
        }},
    )

    def reject_git_enumeration(_: Path) -> list[str]:
        pytest.fail("registered local-project observation called Git enumeration")

    monkeypatch.setattr(observations, "_enumerate", reject_git_enumeration)
    initial_observed, events, known, metrics = coherence._observe(session, {})
    initial = initial_observed["repositories"]["local-project"]
    assert known is True
    assert events == []
    assert metrics["enumerated_repositories"] == ["local-project"]
    first_catalogue = json.loads(Path(initial["artifact"]).read_text(encoding="utf-8"))
    assert first_catalogue["version_control"] == "none"
    assert first_catalogue["material"]["project_identity"] == (
        "mncs.local-project:local-project"
    )
    first_digest = first_catalogue["material"]["content_digest"]

    original = source.stat()
    source.write_text("other", encoding="utf-8")
    os.utime(source, ns=(original.st_atime_ns, original.st_mtime_ns))
    changed_observed, events, known, _ = coherence._observe(session, initial_observed)
    changed = changed_observed["repositories"]["local-project"]
    assert known is True
    changed_catalogue = json.loads(Path(changed["artifact"]).read_text(encoding="utf-8"))
    assert changed_catalogue["material"]["content_digest"] != first_digest
    assert events == [{
        "kind": "repository.content_changed",
        "checkout": str(checkout),
        "project_identity": "mncs.local-project:local-project",
        "previous_content_digest": first_digest,
        "content_digest": changed_catalogue["material"]["content_digest"],
        "repository": "local-project",
    }]
    changed_events = events
    unchanged_observed, events, known, _ = coherence._observe(session, changed_observed)
    unchanged = unchanged_observed["repositories"]["local-project"]
    assert known is True
    assert unchanged == changed
    assert events == []

    spec = coherence.declarations()
    event_mask = coherence._event_mask(changed_events, spec)
    interested = {
        name for name, indices in spec["passes"].items()
        if event_mask & sum(1 << index for index in indices)
    }
    assert interested == set(spec["passes"])

    moved_checkout = tmp_path / "renamed-local-project"
    checkout.rename(moved_checkout)
    session.snapshot["selected_checkouts"]["local-project"]["path"] = str(moved_checkout)
    moved_observed, events, known, metrics = coherence._observe(
        session, unchanged_observed,
    )
    moved = moved_observed["repositories"]["local-project"]
    moved_catalogue = json.loads(Path(moved["artifact"]).read_text(encoding="utf-8"))
    assert known is True
    assert metrics["errors"] == []
    assert moved_catalogue["material"]["project_identity"] == (
        "mncs.local-project:local-project"
    )
    assert moved_catalogue["material"]["content_digest"] == (
        changed_catalogue["material"]["content_digest"]
    )
    assert moved_catalogue["material"]["checkout_identity"] != (
        changed_catalogue["material"]["checkout_identity"]
    )
    assert events == [{
        "kind": "repository.checkout_changed",
        "project_identity": "mncs.local-project:local-project",
        "previous_checkout": str(checkout),
        "checkout": str(moved_checkout),
        "previous_checkout_identity": changed_catalogue["material"]["checkout_identity"],
        "checkout_identity": moved_catalogue["material"]["checkout_identity"],
        "repository": "local-project",
    }]


def test_registered_non_git_observation_rejects_registration_identity_change(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "local-project"
    (checkout / ".mncs").mkdir(parents=True)
    manifest = {
        "schema_version": "mncs-family.repository-manifest/v0alpha1",
        "repository": "local-project",
        "revision": 1,
        "environment_registration": {
            "kind": "non-git-project",
            "identity": "mncs.local-project:local-project",
        },
    }
    manifest_path = checkout / ".mncs" / "project.json"
    manifest_path.write_text(json.dumps(manifest) + "\n", encoding="utf-8")
    session = SimpleNamespace(
        state_dir=tmp_path / "state",
        session_id="ses_local_project_identity_change",
        snapshot={"workspace": {"root": str(tmp_path)}},
    )
    previous, _, _ = observations.observe_repository(session, checkout, None)
    manifest["environment_registration"]["identity"] = "mncs.local-project:other"
    manifest_path.write_text(json.dumps(manifest) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="registration identity changed"):
        observations.observe_repository(session, checkout, previous)


def test_missing_registered_project_records_unavailable_without_git_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    checkout = tmp_path / "local-project"
    (checkout / ".mncs").mkdir(parents=True)
    (checkout / ".mncs" / "project.json").write_text(json.dumps({
        "schema_version": "mncs-family.repository-manifest/v0alpha1",
        "repository": "local-project",
        "revision": 1,
        "environment_registration": {
            "kind": "non-git-project",
            "identity": "mncs.local-project:local-project",
        },
    }) + "\n", encoding="utf-8")
    session = SimpleNamespace(
        state_dir=tmp_path / "state",
        session_id="ses_missing_local_project",
        snapshot={"workspace": {"root": str(tmp_path)}, "selected_checkouts": {
            "local-project": {
                "path": str(checkout),
                "version_control": "none",
                "project_identity": "mncs.local-project:local-project",
            },
        }},
    )
    initial, _, known, _ = coherence._observe(session, {})
    assert known is True
    previous = initial["repositories"]["local-project"]
    shutil.rmtree(checkout)

    def reject_git_enumeration(_: Path) -> list[str]:
        pytest.fail("missing registered project fell back to Git enumeration")

    monkeypatch.setattr(observations, "_enumerate", reject_git_enumeration)
    observed, events, known, metrics = coherence._observe(session, initial)
    assert known is False
    assert observed["repositories"]["local-project"] == previous
    assert events == [{
        "kind": "repository.unavailable",
        "repository": "local-project",
        "checkout": str(checkout),
        "reason_code": "local-project-unavailable",
        "reason": "registered local project is unavailable",
    }]
    assert metrics["errors"][0]["recovery_reason"] == (
        "registered local project is unavailable"
    )
    spec = coherence.declarations()
    event_mask = coherence._event_mask(events, spec)
    interested = {
        name for name, indices in spec["passes"].items()
        if event_mask & sum(1 << index for index in indices)
    }
    assert interested == set(spec["passes"])
