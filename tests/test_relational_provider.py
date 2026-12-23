"""Real session and signed replica documents confined to a temporary directory."""

import json
import subprocess
import time
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mncs_rights_provenance import continuity as c
from mncs_rights_provenance import provider
from mncs_rights_provenance import relations as r

from mncs_env import relational, sessions, workspace
from mncs_env.session_store import open_store


def fixture(root, request):
    now = int(time.time())
    start, end = now - 10, now + 300
    signing = Ed25519PrivateKey.generate()
    peers = {p: Ed25519PrivateKey.generate() for p in ("north", "south")}

    def save(name, data):
        path = root / name
        path.write_text(json.dumps(data))
        return str(path)

    def public(k):
        return k.public_key().public_bytes_raw().hex()

    def publish(gen, prev, fail=None):
        evidence = {}
        rows = []
        for dim in r.DIMENSIONS:
            row = r.Relation(
                request.participant,
                request.intent,
                request.effects[0],
                dim,
                r.Verdict.FAIL if dim == fail else r.Verdict.PASS,
                "pending",
            )
            signature = signing.sign(c.observation(row, "test", gen, start, end))
            digest = sha256(signature).hexdigest()
            evidence[digest] = signature.hex()
            rows.append(replace(row, evidence=digest))
        snap = r.Snapshot("test", gen, start, end, tuple(rows))
        head = c.Head("test", gen, snap.digest, prev)
        save(
            "bundle",
            {
                "head": asdict(head),
                "start": start,
                "end": end,
                "rows": [asdict(row) for row in rows],
                "evidence": evidence,
            },
        )
        for p, k in peers.items():
            report = c.Report(head, now, "pending")
            sig = k.sign(c.report_statement(p, report))
            save(
                p,
                {
                    **asdict(report),
                    "signature": sig.hex(),
                    "evidence": sha256(sig).hexdigest(),
                },
            )
        return head

    anchor = publish(1, None)
    config = Path(
        save(
            "config",
            {
                "anchor": asdict(anchor),
                "peers": {
                    p: {"endpoint": str(root / p), "key": public(k)}
                    for p, k in peers.items()
                },
                "max_age": 120,
                "database": str(root / "state.db"),
                "bundle": str(root / "bundle"),
                "evidence_key": public(signing),
            },
        )
    )
    provider.initialize(config)
    return config, publish, anchor


def test_signed_session(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    state = tmp_path / "state"
    store = open_store(state, "store", verify_on_open=False)
    repo = "mncs-compiler"
    checkout = root / repo
    subprocess.run(["git", "init", "-q", "-b", "main", str(checkout)], check=True)

    def commit():
        subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "-c",
                "user.name=Proof",
                "-c",
                "user.email=proof@example.invalid",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "test",
            ],
            check=True,
        )

    commit()
    env = sessions.resolve_environment(
        definition={
            "name": "proof",
            "intent": {"goal": "proof", "repositories": [repo]},
        },
        workspace_root=root,
        state_dir=state,
        consumer_id="tester",
        store=store,
    )
    session = sessions.Session.create(
        state_dir=state,
        environment=env,
        consumer_id="tester",
        authenticated_principal_id="participant",
        store=store,
    )
    for step in ("resolving", "ready", "active"):
        session.transition(step, "proof")

    def observe():
        record = workspace.inspect_repo(checkout, _refresh=True).record()
        return sessions._repo_facts({"repositories": [record]})[repo]

    facts = observe()
    effect = r.Effect(
        relational.effect_key(repo, facts, repo, None), facts["head"], "write"
    )
    request = r.Request("participant", session.session_id, (effect,))
    config, publish, anchor = fixture(tmp_path, request)
    monkeypatch.setenv("MNCS_RELATIONS_CONFIG", str(config))

    def check(**kw):
        return session.check(
            action="write", target=repo, repo_facts={repo: {**facts, **kw}}
        )

    result = check()
    assert (
        result["verdict"] == "allow" and result["relations"]["outcome"] == "Proceed"
    ), result
    unfinished = checkout / "unfinished.mncs"
    unfinished.write_text("preserve")
    dirty = check(**observe())
    assert dirty["verdict"] == "defer" and dirty["decision_domain"] == "coordination", (
        dirty
    )
    assert unfinished.read_text() == "preserve"
    unfinished.unlink()
    commit()
    changed = check()
    assert changed["verdict"] == "defer"
    assert changed["event_reference"]["type"] == "authority.evidence-deferred"
    subprocess.run(
        ["git", "-C", str(checkout), "switch", "-q", "-c", "proof", facts["head"]],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(checkout), "branch", "-m", "main", "later"], check=True
    )
    subprocess.run(["git", "-C", str(checkout), "branch", "-m", "main"], check=True)
    second = publish(2, anchor.digest, "coordination")
    assert check()["relations"]["outcome"] == "Coordinate"
    publish(3, second.digest, "right")
    assert check()["verdict"] == "deny"
    publish(1, None)
    assert check()["verdict"] == "defer"
    (tmp_path / "south").unlink()
    assert check()["verdict"] == "defer"
