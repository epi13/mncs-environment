"""Operational acceptance of compact authenticated entry and Git observation."""
import copy
import subprocess
from types import SimpleNamespace

import pytest

from mncs_env import entry, sessions, workspace


def test_fresh_entry_keeps_selected_checkout_and_other_repositories():
    selected = {"app": {"path": "/work/app/w7", "checkout_identity": "id7"}}
    refs = [dict(repository="app", observed_path="app/w%d" % i, checkout_identity="id%d" % i,
                 observation="current", clean=i != 7, branch="b%d" % i) for i in range(30)]
    refs.append(dict(repository="provider", observed_path="provider", observation="current"))
    rows = [dict(repository="app", path="/work/app/w7", dirty=True)]
    rows += [dict(repository="app", path="/work/app/w%d" % i) for i in range(19)]
    context = dict(projects=rows, project_count=31, projects_truncated=True,
                   actions={"workspace": {"argv": ["inspect"]}},
                   continuation=dict(repositories=refs[:16], claim_ids=[], foreign_claims=[{"id": "x"}]))
    snapshot = dict(selected_checkouts=selected, campaign=dict(repository_refs=refs))
    snapshot_before = copy.deepcopy(snapshot)
    entry._compact_checkout_summary(snapshot, context)
    assert context["projects"] == [rows[0]]
    assert context["project_count"] == 31 and context["projects_truncated"]
    c = context["continuation"]
    assert c["repositories"][0]["checkout_identity"] == "id7"
    assert c["repositories"][0]["clean"] is False
    assert c["repositories"][1]["repository"] == "provider"
    assert c["repositories_omitted"] == 29
    assert c["foreign_claims"] == [{"id": "x"}]
    assert snapshot == snapshot_before


@pytest.mark.parametrize("claims,selected", [(["active"], {"app": {"path": "/app"}}), ([], {})])
def test_unresolved_or_claimed_entry_keeps_detailed_rows(claims, selected):
    context = dict(projects=[dict(repository="app", path="/app")] * 20,
                   projects_truncated=True, continuation=dict(claim_ids=claims, repositories=[]))
    before = copy.deepcopy(context)
    entry._compact_checkout_summary({"selected_checkouts": selected}, context)
    assert context == before


def test_campaign_git_probe_counts_and_detached_head(tmp_path, monkeypatch):
    root = tmp_path / "repo with spaces"
    root.mkdir()
    def git(*argv):
        return subprocess.check_output(["git", "-C", str(root), *argv], text=True).strip()
    git("init", "-q", "-b", "topic")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "commit", "-q", "--allow-empty", "-m", "initial")
    head = git("rev-parse", "HEAD")
    session = object.__new__(sessions.Session)
    session.session_id = "test"
    session.snapshot = {"workspace": {"root": str(tmp_path), "repositories": [
        {"name": "app", "path": str(root)}]}}
    original = workspace._git
    calls = []
    def counted(path, *args, **kw):
        calls.append(args[0])
        return original(path, *args, **kw)
    monkeypatch.setattr(workspace, "_git", counted)
    row, = session._campaign_repository_refs({})
    assert (row["branch"], row["head"], row["clean"]) == ("topic", head, True)
    assert sorted(calls) == ["config", "rev-parse", "status"]
    git("checkout", "-q", "--detach")
    (root / "dirty").write_text("change")
    row, = session._campaign_repository_refs({})
    assert (row["branch"], row["clean"], row["dirty_entry_count"]) == (None, False, 1)
    monkeypatch.setattr(workspace, "_git", lambda path, *args, **kw:
                        None if args[0] == "status" else original(path, *args, **kw))
    assert session._campaign_repository_refs({}) == []


@pytest.mark.parametrize("proof,original,keep", [(4, True, True), (None, True, False),
                                                 (5, True, False), (4, False, False),
                                                 (True, True, False)])
def test_promotion_keeps_only_proven_directory(proof, original, keep):
    from collections import OrderedDict
    from mncs_env.store_backend import StoreBackend

    backend = object.__new__(StoreBackend)
    writer = SimpleNamespace(read_only=False)
    reader = SimpleNamespace(read_only=True, open_writable_companion=lambda: (writer, proof))
    backend._store = reader
    backend._api = (None, None, None)
    backend._binding_cache_store = reader if original else object()
    index = object()
    backend._binding_directories = OrderedDict([(1, object()), (4, index)])
    backend._claim_payload_cache = {"old": True}
    backend._scope_grant_event_cache = {"old": True}
    backend._ensure_writable()
    assert backend._store is writer and backend._promotion_owner is reader
    assert backend._binding_directories == ({4: index} if keep else {})
    assert not backend._claim_payload_cache and not backend._scope_grant_event_cache


def test_legacy_store_promotion_rebuilds_directory(tmp_path):
    from mncs_env.store_backend import StoreBackend

    backend = object.__new__(StoreBackend)
    backend.path = tmp_path
    backend._api = (lambda path, **opts: (path, opts), None, None)
    backend._store = SimpleNamespace(read_only=True, session="native")
    backend._binding_directories = {2: object()}
    backend._ensure_writable()
    assert backend._store == (tmp_path, {"session": "native", "verify_on_open": False})
    assert not backend._binding_directories


def test_first_page_keeps_project_tests_before_protected_toolchain():
    def row(provider, name):
        return dict(provider=provider, capability=f"{provider}:{name}", binding_id=name)

    upstream = [row("compiler", f"test/t{i}") for i in range(27)]
    checks = [row("doctor", "test/cli"), row("doctor", "verification-executor/repair")]
    other = [row("doctor", "projection-health"), row("doctor", "analysis")]
    # Include a similarly named provider and a misleading capability namespace.
    foreign = [row("doctor-extra", "test/a"), dict(provider="other", capability="doctor:test/b")]
    available = upstream + other + foreign + checks
    before = copy.deepcopy(available)
    page = sessions._first_capabilities(available, ["doctor"], 20)
    assert page == checks + other + upstream[:16]
    assert available == before
    assert sessions._first_capabilities(available, [], 20) == upstream[:20]
    assert sessions._first_capabilities(available, ["doctor"], 1) == checks[:1]
    assert sessions._first_capabilities(available, ["doctor"], 0) == []
    assert sessions._first_capabilities(available, ["doctor"], 40) == checks + other + upstream + foreign


def test_first_page_preserves_binding_identity_and_stable_ties():
    rows = [dict(provider="app", capability="app:test/x", binding_id=str(i)) for i in range(21)]
    assert sessions._first_capabilities(rows, ["app"], 20) == rows[:20]
    other = dict(provider="app", capability=None)
    assert sessions._first_capabilities([other, *rows], ["app"], 2) == rows[:2]
