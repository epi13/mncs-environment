"""Ambient projection coherence: composition around native policy.

Fixture sessions drive the REAL automation planner entrypoint and the
REAL doc admission native module through fixture provider stubs, so
gate/proceed/defer/escalate behavior is genuinely native while
workspaces stay hermetic. Renders are deterministic fixture bytes.
Skipped cleanly without the mncs toolchain.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "mncs-env"
sys.path.insert(0, str(ROOT))

from mncs_env import claims as claims_module  # noqa: E402
from mncs_env import projections as projections_module  # noqa: E402
from mncs_env import structure as structure_module  # noqa: E402
from mncs_env.session_store import open_store  # noqa: E402

REAL_ROOT = ROOT.parent
REAL_AUTOMATION_TOOLS = REAL_ROOT / "mncs-automation" / "tools"
REAL_DOC_TOOLS = REAL_ROOT / "mncs-doc" / "tools"


def find_mncs() -> str | None:
    for candidate in (
        os.environ.get("MNCS_BIN"),
        os.environ.get("MNCS_BINARY"),
        str(REAL_ROOT / "mncs-language" / "target" / "release" / "mncs"),
        str(REAL_ROOT / "mncs-language" / "target" / "debug" / "mncs"),
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


MNCS_BIN = find_mncs()
NEED_MNCS = unittest.skipUnless(
    MNCS_BIN is not None
    and REAL_AUTOMATION_TOOLS.is_dir() and REAL_DOC_TOOLS.is_dir(),
    "mncs toolchain or provider checkouts unavailable")


PLANNER_STUB = '''\
import os
import runpy
import sys


def main(argv):
    if os.environ.get("MNCS_FIXTURE_PLANNER_MODE") == "fail":
        print("fixture planner forced failure", file=sys.stderr)
        return 2
    tools = os.environ["MNCS_AUTOMATION_TOOLS"]
    sys.argv = ["reconcile.py", *argv]
    try:
        runpy.run_path(os.path.join(tools, "reconcile.py"),
                       run_name="__main__")
    except SystemExit as done:
        return int(done.code or 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''

RENDER_STUB = '''\
import hashlib
import os
import runpy
import sys
from pathlib import Path


def render(argv):
    inputs = Path(argv[argv.index("--inputs") + 1])
    output = Path(argv[argv.index("--output") + 1])
    mode = os.environ.get("MNCS_FIXTURE_RENDER_MODE", "ok")
    if mode == "fail":
        print("fixture renderer forced failure", file=sys.stderr)
        return 2
    if mode == "mutate-inputs":
        (inputs / "zzz-race.md").write_text("mid-render mutation\\n")
    digest = hashlib.sha256()
    for member in sorted(inputs.rglob("*")):
        if member.is_file() and not member.is_symlink():
            digest.update(str(member.relative_to(inputs)).encode())
            digest.update(b"\\0")
            digest.update(member.read_bytes())
    body = ("RENDER:" + digest.hexdigest() + "\\n").encode()
    if mode == "nondeterministic":
        body += ("NONCE:" + str(os.getpid()) + "\\n").encode()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(body)
    return 0


def main(argv):
    if argv and argv[0] == "render":
        return render(argv[1:])
    tools = os.environ["MNCS_DOC_TOOLS"]
    sys.argv = ["project.py", *argv]
    try:
        runpy.run_path(os.path.join(tools, "project.py"),
                       run_name="__main__")
    except SystemExit as done:
        return int(done.code or 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


VERIFY_STUB = '''\
import json
import os
import sys


def main():
    mode = os.environ.get("MNCS_FIXTURE_VERIFY_MODE", "pass")
    if mode == "crash":
        print("fixture verifier forced crash", file=sys.stderr)
        return 3
    verdict = "fail" if mode == "fail" else "pass"
    print(json.dumps({"schema_version": "mncs.check-result/1",
                      "verdict": verdict}))
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


VERIFICATION_COHERENCE_STUB = '''\
import json
import sys
from pathlib import Path


def main(argv):
    request = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    verdicts = []
    summary = {"obligations": len(request["obligations"]), "current": 0,
               "queued": 0, "deferred": 0, "failed": 0, "unknown": 0,
               "contradictory": 0, "unsupported": 0, "unresolved": 0,
               "excluded": 0}
    for item in request["obligations"]:
        evidence = item["external_evidence"]
        admitted = (item["external_evidence_present"]
                    and evidence["obligation"] == item["identity"]
                    and bool(evidence["subject_digest"])
                    and bool(evidence["evidence_id"]))
        if item["lifecycle"] not in ("permanent", "transitional", "scheduled"):
            status, reason = "not_selected", "lifecycle_excluded"
            summary["excluded"] += 1
        elif item["executor_kind"] == "external_integration" and admitted:
            status, reason = "current", "evidence_current"
            summary["current"] += 1
            summary["failed"] += evidence["verdict"] == "FAIL"
            summary["unknown"] += evidence["verdict"] == "UNKNOWN"
        elif item["executor_kind"] == "external_integration":
            status, reason = "not_selected", "executor_not_runnable"
            summary["unsupported"] += 1
        else:
            status, reason = "not_selected", "executor_not_runnable"
            summary["unsupported"] += 1
        verdicts.append({"identity": item["identity"], "status": status,
                         "reason": reason, "deferred": False,
                         "verdict_known": admitted,
                         "verdict": evidence["verdict"] if admitted else "UNKNOWN",
                         "evidence_id": evidence["evidence_id"] if admitted else "",
                         "resolved_test_identities": [], "unresolved_count": 0})
    result = {"schema_version": "mncs.test-verification-coherence/1",
              "verdicts": verdicts, "run_queue": [], "summary": summary}
    Path(argv[1]).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''


def fixture_bytes(inputs: Path) -> bytes:
    digest = hashlib.sha256()
    for member in sorted(inputs.rglob("*")):
        if member.is_file() and not member.is_symlink():
            digest.update(str(member.relative_to(inputs)).encode())
            digest.update(b"\0")
            digest.update(member.read_bytes())
    return ("RENDER:" + digest.hexdigest() + "\n").encode()


def git(repo: Path, *argv: str) -> None:
    subprocess.run(["git", "-C", str(repo), *argv], check=True,
                   capture_output=True, text=True, timeout=60)


def git_init(repo: Path) -> None:
    for argv in (["init", "-q", "-b", "main"], ["add", "."],
                 ["-c", "user.name=Projection Test",
                  "-c", "user.email=projection@example.invalid",
                  "commit", "-qm", "fixture"]):
        git(repo, *argv)


class ProjectionFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mncs-projections-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.work = self.base / "work"
        self.entry = self.work / "entry"
        self.entry.mkdir(parents=True)
        self.state = self.base / "state"
        self.env = {"MNCS_BIN": MNCS_BIN or "",
                    "MNCS_AUTOMATION_TOOLS": str(REAL_AUTOMATION_TOOLS),
                    "MNCS_DOC_TOOLS": str(REAL_DOC_TOOLS),
                    "MNCS_TEST_NATIVE": str(REAL_ROOT / "mncs-test" / "native"),
                    "MNCS_LANGUAGE_ROOT": str(REAL_ROOT / "mncs-language")}
        self._write_provider(
            "mncs-automation", "automation-reconciliation",
            "tools/stub.py", ["plan"], PLANNER_STUB)
        self._write_provider(
            "mncs-doc", "documentation-projection",
            "tools/stub.py", [], RENDER_STUB)
        self._write_coherence_provider()
        self.target_doc = self._write_target(
            "target-doc", "whole-file", "docs/out.generated.md")
        self.target_region = self._write_target(
            "target-region", "region", "README.md")
        entry = self.entry
        (entry / ".mncs").mkdir(parents=True)
        definition = {
            "name": "fixture-projections", "workspace_root": "..",
            "workspace_scope": {
                "kind": "workspace",
                "repositories": ["mncs-automation", "mncs-doc",
                                 "fixture-test", "target-doc", "target-region"]},
            "required_capabilities": [
                "mncs-automation:automation-reconciliation",
                "mncs-doc:documentation-projection",
                "mncs.test-verification-coherence/1"],
            "intent": {"goal": "exercise ambient projections",
                       "repositories": ["target-doc", "target-region"]}}
        (entry / ".mncs" / "environment.json").write_text(
            json.dumps(definition))
        self.entry = entry

    def _write_coherence_provider(self) -> Path:
        root = self.entry / "fixture-test"
        (root / ".mncs").mkdir(parents=True)
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "coherence.py").write_text(
            VERIFICATION_COHERENCE_STUB)
        (root / ".mncs" / "project.json").write_text(json.dumps({
            "schema_version": "mncs-family.repository-manifest/v0alpha1",
            "repository": "fixture-test", "contracts": {"provides": []}}))
        (root / "family-semantic-contracts-v1.json").write_text(json.dumps({
            "schema_version": "commons.mncs.semantic-contract-declarations/v1",
            "repository_id": "fixture-test", "revision": "1",
            "provides": [{
                "contract_identity": "mncs.test-verification-coherence/1",
                "contract_revision": "1",
                "canonical_entrypoint": "fixture-coherence",
                "status": "native_canonical",
                "invocation": {"kind": "python",
                               "path": "tools/coherence.py"}}],
            "consumes": []}))
        git_init(root)
        return root

    def _write_provider(self, repo: str, contract: str, script: str,
                        fixed_argv: list[str], stub: str) -> Path:
        root = self.entry / repo
        (root / ".mncs").mkdir(parents=True)
        (root / "tools").mkdir(parents=True)
        (root / script).write_text(stub)
        manifest = {"schema_version": "mncs-family.repository-manifest/v0alpha1",
                    "repository": repo,
                    "contracts": {
                        "provides": [{
                            "contract": contract, "version": "1",
                            "kind": "test-fixture", "stability": "experimental",
                            "effects": ["read"],
                            "fingerprint_sources": [script],
                            "invocation": {"kind": "python", "path": script,
                                           "fixed_argv": fixed_argv}}]}}
        (root / ".mncs" / "project.json").write_text(json.dumps(manifest))
        git_init(root)
        return root

    def _write_target(self, repo: str, output_kind: str,
                      output: str) -> Path:
        root = self.entry / repo
        (root / ".mncs").mkdir(parents=True)
        inputs = root / "docs" / "rfcs"
        inputs.mkdir(parents=True)
        (inputs / "0001.md").write_text(f"# RFC 0001: {repo} foundation\n")
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "verify_projection.py").write_text(VERIFY_STUB)
        identity = f"{repo}.projection-check"
        declaration: dict = {
            "id": f"{repo}:index", "template": "fixture-render",
            "inputs": ["docs/rfcs"], "output": output,
            "output_kind": output_kind,
            "provider_capability": "mncs-doc:documentation-projection",
            "render_argv": ["render", "--inputs", "{checkout}/docs/rfcs",
                            "--output", "{artifact}/rendered.md"],
            "policy": "ambient-safe",
            "verification": {
                "obligations": [f"{repo}:verification-executor/{identity}"]}}
        if output_kind == "region":
            declaration["admit"] = {"sources": 1, "template_present": True,
                                    "create_allowed": True}
            body = fixture_bytes(root / "docs" / "rfcs")
            (root / output).write_text(
                f"# {repo}\n\nHuman intro.\n\n"
                "<!-- MNCS:generated:begin -->\n" + body.decode() +
                "<!-- MNCS:generated:end -->\n\nHuman outro.\n")
        else:
            (root / output).parent.mkdir(parents=True, exist_ok=True)
            (root / output).write_bytes(
                fixture_bytes(root / "docs" / "rfcs"))
        declaration['bootstrap_digest'] = projections_module.bytes_digest((root / output).read_bytes())
        inventory = {"repository": repo,
                     "obligations": [{
                         "identity": identity,
                         "lifecycle": "permanent",
                         "executor": {
                             "provider": repo,
                             "kind": "external_integration",
                             "argv": ["python3", "tools/verify_projection.py"],
                             "working_directory": ".",
                             "timeout_seconds": 60,
                             "effects": ["verify"],
                             "ephemeral_roots": []}}]}
        (root / ".mncs" / "verification.json").write_text(
            json.dumps(inventory))
        manifest = {"schema_version": "mncs-family.repository-manifest/v0alpha1",
                    "repository": repo,
                    "contracts": {"provides": []},
                    "verification": {
                        "obligation_inventory": ".mncs/verification.json"},
                    "projections": [declaration]}
        (root / ".mncs" / "project.json").write_text(json.dumps(manifest))
        git_init(root)
        return root

    def run_cli(self, *argv: str, extra_env: dict | None = None,
                backend: str = "file"):
        env = dict(os.environ)
        env.update(self.env)
        env.update(extra_env or {})
        result = subprocess.run(
            [sys.executable, str(CLI), "--state-dir", str(self.state),
             "--persistence", backend, *argv], cwd=str(self.entry),
            capture_output=True, text=True, timeout=180, env=env)
        try:
            payload = json.loads(result.stdout or result.stderr)
        except ValueError:
            payload = {"raw_stdout": result.stdout,
                       "raw_stderr": result.stderr}
        return result.returncode, payload

    def enter(self, consumer: str, **kwargs):
        return self.run_cli("enter", "--consumer", consumer, **kwargs)

    def projection_summary(self, payload) -> dict:
        return payload["projection"]["summary"]

    def checkout_state(self, repo: Path) -> dict:
        completed = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain=v1"],
            capture_output=True, text=True, check=True, timeout=60)
        return {"porcelain": completed.stdout}

    def acquire_foreign(self, repository: str, paths: list[str]):
        store = open_store(self.state, "file")
        return claims_module.acquire(
            store, repository=repository, session_id="foreign-session",
            consumer_id="other-agent", basis="explicit-claim",
            reason="fixture foreign work", ttl_hours=1,
            scope={"kind": "paths", "paths": paths},
            checkout_facts={"dirty": False})

    def release_foreign(self, repository: str):
        store = open_store(self.state, "file")
        claims_module.release(store, session_id="foreign-session",
                              repository=repository)

    def commit_all(self, repo: Path, message: str):
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=Projection Test",
            "-c", "user.email=projection@example.invalid",
            "commit", "-qm", message)


@NEED_MNCS
class AmbientWholeFileTests(ProjectionFixture):
    def test_planner_deferral_exposes_read_only_provider_diagnostic(self):
        from mncs_env import projections, sessions

        code, entered = self.enter("planner-diagnostic")
        self.assertEqual(code, 0, entered)
        output = self.target_doc / "docs/out.generated.md"
        before = output.read_bytes()
        (self.target_doc / "docs/rfcs/0002.md").write_text(
            "# RFC 0002: planner diagnostic\n")
        self.commit_all(
            self.target_doc, "advance source for planner diagnostic",
        )
        session = sessions.Session.open(
            state_dir=self.state, session_id=entered["session_id"],
            backend="file",
        )
        try:
            session.snapshot["bindings"] = [
                binding for binding in session.snapshot.get("bindings", [])
                if binding.get("capability") != projections.PLANNER_CAPABILITY
            ]
            workspace = dict(session.snapshot.get("workspace") or {})
            workspace["consumed_provider_diagnostics"] = {
                "schema_version": (
                    "mncs.environment.consumed-provider-diagnostics/1"
                ),
                "status": "complete",
                "count": 1,
                "limit": 32,
                "omitted_count": 0,
                "items": [{
                    "capability": projections.PLANNER_CAPABILITY,
                    "code": "provider-checkout-dirty",
                    "consumers": ["mncs-environment"],
                    "provider_checkout_selected": False,
                    "authority_scope": "workspace-read-only",
                }],
            }
            session.snapshot["workspace"] = workspace
            with mock.patch.dict(os.environ, self.env):
                report = projections.ambient_pass(
                    session, only="target-doc:index",
                )
            evidence = projections.read_evidence(session)["evidence"]
        finally:
            session.close()

        self.assertEqual(report["summary"]["pending"], 1)
        result = evidence["results"][0]
        self.assertEqual(result["outcome"], "deferred")
        self.assertEqual(result["gate_reason"], "planner-unavailable")
        self.assertEqual(
            result["planner_binding_context"],
            {
                "capability": "mncs-automation:automation-reconciliation",
                "binding_status": "not-bound",
                "request_status": "not-attempted",
                "provider_diagnostic": {
                    "code": "provider-checkout-dirty",
                    "authority_scope": "workspace-read-only",
                    "provider_checkout_selected": False,
                    "consumers": ["mncs-environment"],
                },
                "provider_diagnostic_status": "matched",
            },
        )
        self.assertEqual(output.read_bytes(), before)

    def test_applied_outputs_carry_deterministic_permissions(self):
        import stat
        self.enter('permissions')
        (self.target_doc / 'docs/rfcs/0002.md').write_text('# RFC 0002: perms\\n')
        self.commit_all(self.target_doc, 'advance source for permissions')
        code, _ = self.enter('permissions')
        self.assertEqual(code, 0)
        mode = stat.S_IMODE((self.target_doc / 'docs/out.generated.md').stat().st_mode)
        self.assertEqual(oct(mode), oct(0o644))

    def test_interrupted_replacement_recovers_after_source_advances(self):
        from unittest.mock import patch
        from mncs_env import projections, sessions
        _, entered = self.enter('interrupted')
        (self.target_doc / 'docs/rfcs/0002.md').write_text('# RFC 0002: source advance\n')
        self.commit_all(self.target_doc, 'advance source before interrupted reconciliation')
        session = sessions.Session.open(state_dir=self.state, session_id=entered['session_id'], backend='file')
        session.revalidate()
        original = projections.apply_expected_bytes
        def interrupted(*args, **kwargs):
            result = original(*args, **kwargs)
            self.assertTrue(result[0], result)
            raise RuntimeError('interrupted after atomic replacement')
        try:
            with patch.dict(os.environ, self.env), patch.object(projections, 'apply_expected_bytes', interrupted):
                with self.assertRaisesRegex(RuntimeError, 'interrupted after'):
                    projections.ambient_pass(session, only='target-doc:index')
        finally:
            session.close()
        (self.target_doc / 'docs/rfcs/0003.md').write_text('# RFC 0003: newer source\n')
        self.commit_all(self.target_doc, 'advance source after interrupted write')
        code, recovered = self.enter('interrupted')
        self.assertEqual(code, 0, recovered)
        self.assertEqual(self.projection_summary(recovered)['pending'], 0, recovered)
        self.assertEqual((self.target_doc/'docs/out.generated.md').read_bytes(),
                         fixture_bytes(self.target_doc/'docs/rfcs'))

    def test_concurrent_entries_converge_one_target_without_clobber(self):
        from concurrent.futures import ThreadPoolExecutor
        self.enter('concurrent-one')
        (self.target_doc / 'docs/rfcs/0002.md').write_text('# RFC 0002: concurrent source\n')
        self.commit_all(self.target_doc, 'advance concurrent source')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.enter, ['concurrent-one', 'concurrent-two']))
        for code, result in results:
            self.assertEqual(code, 0, result)
        _, current = self.enter('concurrent-one')
        self.assertEqual(self.projection_summary(current)['pending'], 0)
        self.assertEqual((self.target_doc/'docs/out.generated.md').read_bytes(),
                         fixture_bytes(self.target_doc/'docs/rfcs'))

    def test_missing_current_target_rebuilds_same_source_epoch(self):
        self.enter('missing-current')
        target = self.target_doc / 'docs/out.generated.md'
        expected = target.read_bytes()
        target.unlink()
        code, result = self.enter('missing-current')
        self.assertEqual(code, 0, result)
        self.assertEqual(self.projection_summary(result)['reconciled'], 1, result)
        self.assertEqual(target.read_bytes(), expected)
        _, again = self.enter('missing-current')
        self.assertEqual(self.projection_summary(again)['reconciled'], 0)

    def test_current_entry_converges_without_writes(self):
        before_doc = (self.target_doc / "docs/out.generated.md").read_bytes()
        before_region = (self.target_region / "README.md").read_bytes()
        code, first = self.enter("converge")
        self.assertEqual(code, 0, first)
        summary = self.projection_summary(first)
        self.assertEqual(summary["blockers"], 0, summary)
        self.assertEqual(summary["pending"], 0, summary)
        self.assertEqual(summary["current"], 2, summary)
        # First touch adopts without rewriting current bytes.
        self.assertEqual(
            (self.target_doc / "docs/out.generated.md").read_bytes(),
            before_doc)
        self.assertEqual((self.target_region / "README.md").read_bytes(),
                         before_region)
        self.assertEqual(
            self.checkout_state(self.target_doc)["porcelain"], "")
        self.assertEqual(
            self.checkout_state(self.target_region)["porcelain"], "")

    def test_canonical_advance_reconciles_only_affected(self):
        self.enter("narrow")
        # Post-commit reconciliation: the new input is committed first,
        # so the checkout shows no unknown work when the index follows.
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        region_before = (self.target_region / "README.md").read_bytes()
        code, second = self.enter("narrow")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertEqual(summary["reconciled"], 1, summary)
        self.assertEqual(summary["pending"], 0, summary)
        rendered = (self.target_doc / "docs/out.generated.md").read_bytes()
        self.assertEqual(
            rendered, fixture_bytes(self.target_doc / "docs" / "rfcs"))
        # The unrelated projection stayed current and untouched.
        self.assertEqual((self.target_region / "README.md").read_bytes(),
                         region_before)

    def test_unrelated_human_edit_does_not_stale_projection(self):
        code, _ = self.enter("human")
        self.assertEqual(code, 0)
        before = (self.target_doc / "docs/out.generated.md").read_bytes()
        (self.target_doc / "NOTES.md").write_text("human scratch\n")
        code, second = self.enter("human")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        # Dirt that touches neither the inputs nor the adopted output
        # leaves a converged projection current; nothing is rewritten.
        self.assertEqual(summary["pending_ids"], [], summary)
        self.assertEqual(summary["reconciled"], 0, summary)
        self.assertEqual(
            (self.target_doc / "docs/out.generated.md").read_bytes(),
            before)

    def test_repeated_entry_is_quiet(self):
        _, first = self.enter("quiet")
        first_ref = first["projection"]["evidence"]
        self.assertIn("elapsed_seconds",
                      first["projection"]["summary"])
        code, second = self.enter("quiet")
        self.assertEqual(code, 0, second)
        self.assertIn("elapsed_seconds",
                      second["projection"]["summary"])
        self.assertTrue(second["projection"]["reused"])
        self.assertTrue(
            self.projection_summary(second)["epoch_reused"])
        self.assertEqual(second["projection"]["evidence"], first_ref)

    def test_terse_stays_compact_with_full_evidence_available(self):
        self.enter("compact")
        code, payload = self.run_cli(
            "projections", self._session_id("compact"), "--evidence")
        self.assertEqual(code, 0, payload)
        self.assertIn("evidence", payload)
        self.assertEqual(len(payload["evidence"]["results"]), 2)
        code, terse = self.run_cli(
            "projections", self._session_id("compact"))
        summary = terse["summary"]
        self.assertLess(len(json.dumps(summary)), 800)
        self.assertNotIn("results", summary)

    def test_session_evidence_recorded_per_pass(self):
        _, first = self.enter("evidence")
        session_id = first["session_id"]
        path = (self.state / "sessions" / session_id
                / "projection-artifacts" / "session-evidence.jsonl")
        self.assertTrue(path.is_file())
        entry = json.loads(path.read_text().splitlines()[0])
        self.assertEqual(entry["schema_version"],
                         "mncs.session-evidence/1")
        self.assertEqual(entry["session"], session_id)
        self.assertEqual(len(entry["projections"]), 2)

    def _session_id(self, consumer: str) -> str:
        _, payload = self.enter(consumer)
        return str(payload["session_id"])


@NEED_MNCS
class DeferralTests(ProjectionFixture):
    def test_foreign_claim_defers_then_converges(self):
        _, first = self.enter("claimed")
        session_id = str(first["session_id"])
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        self.acquire_foreign("target-doc", ["docs/out.generated.md"])
        code, blocked = self.enter("claimed")
        self.assertEqual(code, 0, blocked)
        summary = self.projection_summary(blocked)
        self.assertIn("target-doc:index", summary["pending_ids"])
        stale = (self.target_doc / "docs/out.generated.md").read_bytes()
        self.assertNotEqual(
            stale, fixture_bytes(self.target_doc / "docs" / "rfcs"))
        code, evidence = self.run_cli("projections", session_id,
                                      "--evidence")
        reasons = {record["projection"]: record.get("gate_reason")
                   for record in evidence["evidence"]["results"]}
        self.assertEqual(reasons["target-doc:index"],
                         "deferred-foreign-claim")
        self.release_foreign("target-doc")
        code, converged = self.enter("claimed")
        self.assertEqual(code, 0, converged)
        summary = self.projection_summary(converged)
        self.assertNotIn("target-doc:index", summary["pending_ids"])
        self.assertEqual(
            (self.target_doc / "docs/out.generated.md").read_bytes(),
            fixture_bytes(self.target_doc / "docs" / "rfcs"))

    def test_dirty_working_tree_is_never_overwritten(self):
        self.enter("dirty")
        human = self.target_doc / "NOTES.md"
        human.write_text("agent work in progress\n")
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        output_before = (self.target_doc / "docs/out.generated.md").read_bytes()
        code, second = self.enter("dirty")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertIn("target-doc:index", summary["pending_ids"])
        self.assertEqual(human.read_text(), "agent work in progress\n")
        self.assertEqual(
            (self.target_doc / "docs/out.generated.md").read_bytes(),
            output_before)

    def test_hand_edited_output_defers_as_diverged(self):
        self.enter("diverged")
        output = self.target_doc / "docs/out.generated.md"
        output.write_text("hand-edited by a human\n")
        code, second = self.enter("diverged")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertIn("target-doc:index", summary["pending_ids"])
        self.assertEqual(output.read_text(), "hand-edited by a human\n")

    def test_foreign_branch_defers(self):
        self.enter("branchy")
        git(self.target_doc, "checkout", "-qb", "experiment")
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002 on branch")
        code, second = self.enter("branchy")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertIn("target-doc:index", summary["pending_ids"])


@NEED_MNCS
class DegradedProviderTests(ProjectionFixture):
    def test_planner_outage_defers_with_compact_degraded_state(self):
        _, first = self.enter("outage")
        session_id = str(first["session_id"])
        # The epoch must miss for the outage to surface: touch inputs.
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        code, degraded = self.run_cli(
            "projections", session_id,
            extra_env={"MNCS_FIXTURE_PLANNER_MODE": "fail"})
        self.assertEqual(code, 0, degraded)
        summary = degraded["summary"]
        self.assertGreater(summary["degraded"], 0)
        self.assertIn("target-doc:index", summary["pending_ids"])
        # Provider recovery triggers reconsideration on the next pass.
        code, recovered = self.run_cli("projections", session_id)
        self.assertEqual(code, 0, recovered)
        summary = recovered["summary"]
        self.assertEqual(summary["degraded"], 0)
        self.assertNotIn("target-doc:index", summary["pending_ids"])

    def test_nondeterministic_render_withholds_claim(self):
        self.enter("nondet")
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        _, first = self.enter("nondet")
        session_id = str(first["session_id"])
        # Converged above; break determinism for the next render by
        # changing inputs again, then render nondeterministically.
        (self.target_doc / "docs" / "rfcs" / "0003.md").write_text(
            "# RFC 0003: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0003")
        before = (self.target_doc / "docs/out.generated.md").read_bytes()
        code, payload = self.run_cli(
            "projections", session_id,
            extra_env={"MNCS_FIXTURE_RENDER_MODE": "nondeterministic"})
        self.assertEqual(code, 0, payload)
        summary = payload["summary"]
        self.assertIn("target-doc:index", summary["pending_ids"])
        self.assertEqual(
            (self.target_doc / "docs/out.generated.md").read_bytes(), before)
        code, recovered = self.run_cli("projections", session_id)
        self.assertEqual(code, 0, recovered)
        self.assertNotIn("target-doc:index",
                         recovered["summary"]["pending_ids"])


@NEED_MNCS
class RegionTests(ProjectionFixture):
    def test_manual_projected_region_edit_is_protected(self):
        code, first = self.enter('protected-region')
        self.assertEqual(code, 0, first)
        target = self.target_region / 'README.md'
        original = target.read_bytes()
        edited = original.replace(b'RENDER:', b'authored replacement:')
        target.write_bytes(edited)
        code, result = self.enter('protected-region')
        self.assertEqual(code, 0, result)
        self.assertIn('target-region:index', self.projection_summary(result)['pending_ids'])
        self.assertEqual(target.read_bytes(), edited)

        code, evidence = self.run_cli(
            'projections', first['session_id'], '--evidence',
        )
        self.assertEqual(code, 0, evidence)
        row = next(
            item for item in evidence['evidence']['results']
            if item.get('projection') == 'target-region:index'
        )
        begin = b'<!-- MNCS:generated:begin -->'
        end = b'<!-- MNCS:generated:end -->'

        def owned_region(document):
            start = document.index(begin) + len(begin)
            return document[start:document.index(end)]

        def digest(data):
            return 'sha256:' + hashlib.sha256(data).hexdigest()

        self.assertEqual(
            row['output_diagnostic'],
            {
                'target': 'README.md',
                'ownership_scope': 'generated-region',
                'classification': 'manual-divergence',
                'observed_owned_digest': digest(owned_region(edited)),
                'candidate_render_bytes_digest': digest(
                    fixture_bytes(self.target_region / 'docs' / 'rfcs'),
                ),
                'previously_accepted_digest': digest(owned_region(original)),
                'automatic_write': 'withheld',
            },
        )
        self.assertEqual(target.read_bytes(), edited)

    def test_authored_edit_is_preserved_byte_for_byte(self):
        self.enter('authored-region')
        target = self.target_region / 'README.md'
        edited = target.read_bytes().replace(b'Human intro.', 'Durable 文書.\r\n'.encode())
        target.write_bytes(edited)
        (self.target_region / 'docs/rfcs/0002.md').write_text('# RFC 0002: actual source change\n')
        self.commit_all(self.target_region, 'authored region and actual source update')
        code, result = self.enter('authored-region')
        self.assertEqual(code, 0, result)
        self.assertNotIn('target-region:index', self.projection_summary(result)['pending_ids'])
        self.assertIn('Durable 文書.\r\n'.encode(), target.read_bytes())

    def test_region_projection_preserves_prose(self):
        self.enter("prose")
        (self.target_region / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_region, "add RFC 0002")
        code, second = self.enter("prose")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertNotIn("target-region:index", summary["pending_ids"])
        rendered = (self.target_region / "README.md").read_text()
        self.assertIn("Human intro.", rendered)
        self.assertIn("Human outro.", rendered)
        self.assertIn("RENDER:", rendered)

    def test_ambiguous_markers_escalate_without_mutation(self):
        self.enter("ambiguous")
        readme = self.target_region / "README.md"
        readme.write_text(
            "<!-- MNCS:generated:begin -->\na\n<!-- MNCS:generated:end -->\n"
            "<!-- MNCS:generated:begin -->\nb\n<!-- MNCS:generated:end -->\n")
        before = readme.read_bytes()
        code, second = self.enter("ambiguous")
        self.assertEqual(code, 0, second)
        summary = self.projection_summary(second)
        self.assertGreater(summary["blockers"], 0)
        self.assertEqual(readme.read_bytes(), before)

    def test_explicit_only_region_observes_ambiently_applies_explicitly(self):
        manifest_path = (self.target_region / ".mncs" / "project.json")
        manifest = json.loads(manifest_path.read_text())
        manifest["projections"][0]["policy"] = "explicit-only"
        manifest_path.write_text(json.dumps(manifest))
        (self.target_region / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_region, "second RFC, explicit policy")
        before = (self.target_region / "README.md").read_bytes()
        code, first = self.enter("explicit-region")
        self.assertEqual(code, 0, first)
        summary = self.projection_summary(first)
        # Ambiently observed and recorded stale, but never mutated.
        self.assertIn("target-region:index", summary["pending_ids"], summary)
        self.assertEqual((self.target_region / "README.md").read_bytes(),
                         before)
        session_id = first["session_id"]
        code, applied = self.run_cli("projections", session_id,
                                     "--apply", "target-region:index")
        self.assertEqual(code, 0, applied)
        summary = applied["summary"]
        self.assertNotIn("target-region:index",
                         summary.get("pending_ids", []), summary)
        rendered = (self.target_region / "README.md").read_text()
        self.assertIn("Human intro.", rendered)
        self.assertIn("Human outro.", rendered)
        self.assertIn("RENDER:", rendered)


@NEED_MNCS
class HygieneTests(ProjectionFixture):
    def test_no_transient_state_dirties_repositories(self):
        self.enter("hygiene")
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        self.enter("hygiene")
        for repo in (self.target_doc, self.target_region):
            porcelain = self.checkout_state(repo)["porcelain"]
            for line in porcelain.splitlines():
                self.assertNotIn(".mncs/", line, porcelain)
                self.assertTrue(
                    line.endswith("out.generated.md")
                    or line.endswith("README.md"),
                    porcelain)
            self.assertFalse((repo / ".mncs" / "cache").exists())

    def test_restart_preserves_pending_then_converges(self):
        self.enter("restart")
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text(
            "# RFC 0002: follow-up\n")
        self.commit_all(self.target_doc, "add RFC 0002")
        self.acquire_foreign("target-doc", ["docs/out.generated.md"])
        _, blocked = self.enter("restart")
        self.assertIn("target-doc:index",
                      self.projection_summary(blocked)["pending_ids"])
        # A new process generation observes the same pending state.
        _, again = self.enter("restart")
        self.assertIn("target-doc:index",
                      self.projection_summary(again)["pending_ids"])
        self.release_foreign("target-doc")
        _, converged = self.enter("restart")
        self.assertNotIn("target-doc:index",
                         self.projection_summary(converged)["pending_ids"])


class DiscoveryTests(ProjectionFixture):
    def test_invalid_declarations_are_reported_never_run(self):
        root = self.entry / "bad-target"
        (root / ".mncs").mkdir(parents=True)
        (root / ".mncs" / "project.json").write_text(json.dumps({
            "repository": {"name": "bad-target"},
            "projections": [
                {"id": "bad:missing-output", "template": "x",
                 "inputs": [], "provider_capability": "c",
                 "render_argv": [], "policy": "ambient-safe"},
                {"id": "bad:escape", "template": "x", "inputs": [],
                 "output": "../escape.md", "output_kind": "whole-file",
                 "provider_capability": "c", "render_argv": [],
                 "policy": "ambient-safe"},
            ]}))
        declarations, invalid = projections_module.discover_declarations(
            self.entry)
        reasons = {entry.get("reason") for entry in invalid}
        self.assertIn("missing-output", reasons)
        self.assertIn("path-escapes-checkout", reasons)
        self.assertFalse(any(record["repository"] == "bad-target"
                             for record in declarations))

    def test_unselected_directories_are_never_inspected(self):
        decoy = self.entry / "target-decoy"
        (decoy / ".mncs").mkdir(parents=True)
        (decoy / ".mncs" / "project.json").write_text(json.dumps({
            "repository": "target-decoy",
            "projections": [{
                "id": "target-decoy:index", "template": "fixture-render",
                "inputs": ["docs/rfcs"], "output": "docs/out.generated.md",
                "output_kind": "whole-file",
                "provider_capability": "mncs-doc:documentation-projection",
                "render_argv": ["render"], "policy": "ambient-safe"}]}))
        code, first = self.enter("decoy")
        self.assertEqual(code, 0, first)
        session_id = first["session_id"]
        code, payload = self.run_cli("projections", session_id, "--evidence")
        self.assertEqual(code, 0, payload)
        evidence = payload.get("evidence", payload)
        seen = [record.get("projection")
                for record in evidence.get("results", [])]
        self.assertNotIn("target-decoy:index", seen, seen)
        self.assertIn("target-doc:index", seen, seen)

    def test_input_digest_is_deterministic(self):
        first = projections_module.input_digest(
            self.target_doc, ["docs/rfcs"])
        second = projections_module.input_digest(
            self.target_doc, ["docs/rfcs"])
        self.assertIsNotNone(first)
        self.assertEqual(first, second)
        (self.target_doc / "docs" / "rfcs" / "0002.md").write_text("x\n")
        third = projections_module.input_digest(
            self.target_doc, ["docs/rfcs"])
        self.assertNotEqual(first, third)
        self.assertIsNone(
            projections_module.input_digest(self.target_doc, ["nope"]))


class SemanticWhyInterpretationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="mncs-semantic-why-test-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.machine = {
            "id": "fixture:machine-view",
            "repository": "fixture",
            "checkout": str(root),
            "schema_version": projections_module.semantic_sources.SCHEMA,
            "renderer": {"identity": "machine.project-view"},
            "output_kind": "whole-file",
        }
        self.overview = {
            **self.machine,
            "id": "fixture:overview",
            "renderer": {"identity": "human.overview"},
            "output_kind": "region",
        }
        self.session = SimpleNamespace(snapshot={
            "workspace": {"root": str(root)},
            "projection_epoch": {"evidence_ref": "mncs-store:fixture:projections:latest"},
        })
        self.model = {
            "identity": "sha256:current-semantic-state",
            "sources": [{"slot": "manifest", "identity": "sha256:manifest"}],
        }
        self.row = {
            "status": "deferred",
            "canonical_digest": "sha256:accepted-semantic-state",
            "output_diagnostic": {"classification": "manual-divergence"},
            "source": {
                "owned_digest": "sha256:accepted-output",
                "renderer": self.overview["renderer"],
                "semantic": {"sources": [
                    {"slot": "manifest", "identity": "sha256:old-manifest"},
                ]},
            },
        }
        self.evidence = {
            "finished_at": "2026-10-27T20:00:00+00:00",
            "results": [{
                "projection": "fixture:overview",
                "outcome": "deferred",
                "plan": {"gate_reason_name": "manual-divergence"},
                "output_diagnostic": {
                    "classification": "manual-divergence",
                    "candidate_render_bytes_digest": "sha256:candidate",
                },
                "source": {"head": "fixture-head"},
            }],
        }

    def _query(self, *, projection_id=None):
        with (
            mock.patch.object(projections_module, "_workspace_root",
                              return_value=Path(self.temp.name)),
            mock.patch.object(projections_module,
                              "discover_selected_declarations",
                              return_value=([self.machine, self.overview], [])),
            mock.patch.object(projections_module, "source_state",
                              return_value=self.model),
            mock.patch.object(projections_module, "_read_shared_row",
                              return_value=self.row) as read_row,
            mock.patch.object(projections_module.semantic_sources,
                              "output_identity",
                              return_value="sha256:observed-output"),
            mock.patch.object(projections_module, "diagnose_projection",
                              return_value={"code": 0, "diagnostic": None}),
            mock.patch.object(projections_module, "read_evidence",
                              return_value={"evidence": self.evidence}),
        ):
            result = projections_module.interpretation(
                self.session, "fixture", "why", projection_id=projection_id)
        return result, read_row

    def test_exact_semantic_projection_is_inspected_read_only(self):
        result, read_row = self._query(projection_id="fixture:overview")

        self.assertEqual(result["declaration"]["id"], "fixture:overview")
        self.assertEqual(result["current_semantic_state"], self.model)
        self.assertEqual(result["last_verified"], self.row)
        self.assertEqual(result["output_identity"], "sha256:observed-output")
        self.assertEqual(result["health"], {"code": 0, "diagnostic": None})
        self.assertEqual(result["advanced_subjects"], ["manifest"])
        self.assertEqual(result["latest_pass_observation"]["status"], "observed")
        self.assertEqual(result["latest_pass_observation"]["gate_reason"],
                         "manual-divergence")
        self.assertEqual(
            result["latest_pass_observation"]["output_diagnostic"]
            ["candidate_render_bytes_digest"],
            "sha256:candidate",
        )
        self.assertEqual(read_row.call_args.args[1], "fixture:overview")

    def test_default_why_route_retains_machine_view(self):
        result, read_row = self._query()

        self.assertEqual(result["declaration"]["id"], "fixture:machine-view")
        self.assertEqual(read_row.call_args.args[1], "fixture:machine-view")

    def test_unknown_projection_id_is_not_reinterpreted(self):
        with (
            mock.patch.object(projections_module, "_workspace_root",
                              return_value=Path(self.temp.name)),
            mock.patch.object(projections_module,
                              "discover_selected_declarations",
                              return_value=([self.machine, self.overview], [])),
        ):
            with self.assertRaisesRegex(ValueError, "no semantic projection"):
                projections_module.interpretation(
                    self.session, "fixture", "why",
                    projection_id="fixture:unknown")

    def test_selector_is_limited_to_why_interpretation(self):
        with self.assertRaisesRegex(ValueError, "requires the why interpretation"):
            projections_module.interpretation(
                self.session, "fixture", "capabilities",
                projection_id="fixture:overview")


class RepositoryBranchFactTests(unittest.TestCase):
    def branch_fact(self, *, version_control, branch):
        state = SimpleNamespace(
            version_control=version_control, branch=branch, head=None,
            dirty=False, dirty_files=[])
        session = SimpleNamespace(
            session_id="fixture-session",
            store=SimpleNamespace(read_claims=lambda: []),
        )
        with mock.patch.object(projections_module.workspace_module,
                               "inspect_repo", return_value=state):
            return projections_module.repo_facts(
                session, "mncs-alpine", Path("/fixture/mncs-alpine"), [])

    def test_non_git_project_branch_is_not_applicable(self):
        facts = self.branch_fact(version_control="none", branch=None)
        self.assertEqual(facts["branch"],
                         projections_module.BRANCH_NOT_APPLICABLE)

    def test_missing_git_branch_remains_unknown(self):
        facts = self.branch_fact(version_control="git", branch=None)
        self.assertEqual(facts["branch"], projections_module.BRANCH_UNKNOWN)


class ClassifyOutputTests(unittest.TestCase):
    def test_baseline_less_occupied_target_is_protected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "out.md").write_bytes(b"stale\n")
            code, detail = projections_module.classify_output(
                root, "out.md", b"fresh\n",
                {"rendered_digest": None, "canonical_gen": 1,
                 "observed_gen": 0})
            self.assertEqual(code, projections_module.OUTPUT_DIVERGED)
            self.assertEqual(detail, "target-occupied")

    def test_recorded_baseline_still_catches_divergence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "out.md").write_bytes(b"hand-edited\n")
            code, detail = projections_module.classify_output(
                root, "out.md", b"fresh\n",
                {"rendered_digest": projections_module.bytes_digest(
                    b"adopted\n")})
            self.assertEqual(code, projections_module.OUTPUT_DIVERGED)
            self.assertEqual(detail, "output-diverged")


class StructureAuthorityDiagnosticTests(unittest.TestCase):
    def test_unbound_structure_verdict_is_reported_as_authority_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / 'target-repository'
            owner = root / 'structure-owner'
            (checkout / '.mncs').mkdir(parents=True)
            (owner / 'profiles').mkdir(parents=True)
            (owner / 'schemas').mkdir()
            profile = {
                'schema_version': 'mncds.project-structure-profile/1',
                'profile': 'fixture',
                'required_paths': [],
                'artifact_classes': [],
                'rules': [],
            }
            profile_bytes = json.dumps(profile).encode()
            (owner / 'profiles/profile.json').write_bytes(profile_bytes)
            (owner / 'schemas/project-structure-profile-1.schema.json').write_text(
                json.dumps({'type': 'object'}))
            (checkout / '.mncs/project.json').write_text(json.dumps({
                'structure_profile': {
                    'repository': 'structure-owner',
                    'path': 'profiles/profile.json',
                    'identity': 'sha256:' + hashlib.sha256(
                        profile_bytes).hexdigest(),
                },
            }))
            session = SimpleNamespace(snapshot={
                'workspace': {'root': str(root)},
                'selected_checkouts': {
                    'structure-owner': {'path': str(owner)},
                },
            })

            structure = structure_module.inspect_structure(session, checkout)

            self.assertEqual(structure['state'], 'unknown')
            self.assertEqual(
                structure['reason'], 'structure-verdict-provider-unbound')
            self.assertEqual(
                structure['provider_capability'],
                'mncs-doctor:projection-health')
            self.assertEqual(
                projections_module.projection_input_diagnostic(
                    None, structure),
                {
                    'code': 'structure-verdict-provider-unbound',
                    'structure_state': 'unknown',
                    'provider_capability': 'mncs-doctor:projection-health',
                })

    def test_reconcile_evidence_keeps_structure_authority_diagnostic(self):
        from unittest.mock import patch

        diagnostic = {
            'code': 'structure-verdict-provider-unbound',
            'structure_state': 'unknown',
            'provider_capability': 'mncs-doctor:projection-health',
        }
        session = SimpleNamespace(snapshot={}, session_id='fixture-session')
        declaration = {
            'id': 'fixture-repository:project-view',
            'repository': 'fixture-repository',
            'checkout': '/tmp/fixture-repository',
            'output': '.mncs/project-view.json',
        }
        shared = {'version': 1, 'observed_gen': 0,
                  'canonical_gen': 0, 'defer_count': 0}

        with patch.object(projections_module, '_machine_outputs',
                          return_value={}), \
                patch.object(projections_module, 'repo_facts',
                             return_value={'head': 'head'}), \
                patch.object(projections_module, 'claim_facts',
                             return_value={'claim': 1}), \
                patch.object(projections_module, '_read_shared_row',
                             return_value=shared), \
                patch.object(projections_module, '_retain_shared'):
            record = projections_module._reconcile_one(
                session, declaration, None, {}, 'ambient',
                input_diagnostic=diagnostic)

        self.assertEqual(record['gate_reason'], diagnostic['code'])
        self.assertEqual(record['input_diagnostic'], diagnostic)
        self.assertEqual(record['outcome'], 'deferred')
        self.assertEqual(record['verdict'], projections_module.VERDICT_UNKNOWN)

    def test_missing_subject_with_known_structure_stays_input_error(self):
        self.assertEqual(
            projections_module.projection_input_diagnostic(
                None, {'state': 'pass'}),
            {'code': 'inputs-unreadable'})


class DoctorProjectionDiagnosticTests(unittest.TestCase):
    def test_failed_doctor_call_keeps_bounded_diagnostic_and_completion_reference(self):
        response = {
            'status': 'failed',
            'returncode': 1,
            'provider_request_id': 'req_projection_failure',
            'completion_reference': {
                'identity': 'evt_projection_failure',
                'sequence': 117,
                'type': 'invocation.completed',
            },
            'stderr': 'MNE131: call target failed at /private/workspace/file.mncs',
            'stdout': '',
            'truncated': False,
        }
        session = SimpleNamespace(
            _binding=mock.Mock(return_value={
                'binding_id': 'fixture-binding',
                'availability': {'status': 'available'},
            }),
            invoke=mock.Mock(return_value=response),
        )

        result = projections_module.diagnose_projection(
            session, {}, [1, 0, 1], [1, 1, 1])

        self.assertEqual(result['status'], 'failed')
        diagnostic = result['diagnostic']
        self.assertEqual(
            diagnostic['schema_version'],
            'mncs.environment.projection-provider-diagnostic/1')
        self.assertEqual(
            diagnostic['code'], 'doctor-projection-invocation-failed')
        self.assertEqual(diagnostic['provider_error_code'], 'MNE131')
        self.assertEqual(
            diagnostic['completion_reference']['sequence'], 117)
        self.assertTrue(diagnostic['stderr_sha256'].startswith('sha256:'))
        self.assertNotIn('stderr', diagnostic)
        self.assertNotIn('/private/workspace', json.dumps(result))
        self.assertEqual(
            projections_module.projection_health_gate(result),
            ('doctor-projection-failed', diagnostic))

    def test_missing_provider_and_native_repair_decision_remain_fail_closed(self):
        self.assertEqual(
            projections_module.projection_health_gate(None),
            ('doctor-projection-unavailable', None))
        self.assertEqual(
            projections_module.projection_health_gate(
                {'status': 'missing', 'repair': 2}),
            ('missing', None))
        self.assertEqual(
            projections_module.projection_health_gate(
                {'status': 'current', 'repair': 0}),
            (None, None))

    def test_reconciliation_stays_pending_and_records_provider_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory)
            target = checkout / '.mncs/project-view.json'
            target.parent.mkdir()
            original = b'{"repository":"fixture"}\n'
            target.write_bytes(original)
            diagnostic = {
                'schema_version':
                    'mncs.environment.projection-provider-diagnostic/1',
                'code': 'doctor-projection-invocation-failed',
                'capability': 'mncs-doctor:projection-health',
                'provider_error_code': 'MNE131',
            }
            failure = {
                'schema_version': 'mncs.environment.projection-diagnostic/1',
                'status': 'failed',
                'diagnostic': diagnostic,
            }
            declaration = {
                'id': 'fixture:project-view',
                'repository': 'fixture',
                'checkout': str(checkout),
                'output': '.mncs/project-view.json',
                'output_kind': 'whole-file',
                'schema_version': projections_module.semantic_sources.SCHEMA,
                'owner': 'fixture:project-manifest',
                'renderer': {'identity': 'machine.project-view', 'version': '1'},
                'verification': {'required': True},
            }
            shared = {
                'version': 1,
                'canonical_gen': 0,
                'observed_gen': 0,
                'defer_count': 0,
                'canonical_digest': 'sha256:previous-input',
                'rendered_digest': projections_module.bytes_digest(original),
            }
            session = SimpleNamespace(snapshot={}, session_id='fixture-session')

            with (
                mock.patch.object(projections_module, '_machine_outputs',
                                  return_value={}),
                mock.patch.object(projections_module, 'repo_facts',
                                  return_value={'head': 'head', 'branch_name': 'main'}),
                mock.patch.object(projections_module, 'claim_facts',
                                  return_value={'claim': projections_module.CLAIM_NONE}),
                mock.patch.object(projections_module, '_read_shared_row',
                                  return_value=shared),
                mock.patch.object(projections_module.verification_module,
                                  'resolve_declared',
                                  return_value=(projections_module.VERDICT_PASS,
                                                'ev:verified', {}, [])),
                mock.patch.object(projections_module, 'source_state',
                                  return_value={'identity': 'sha256:current-input',
                                                'sources': []}),
                mock.patch.object(projections_module, 'render_cached',
                                  return_value=(original, 'ok', False)),
                mock.patch.object(projections_module.semantic_sources,
                                  'validate_output'),
                mock.patch.object(projections_module.semantic_sources,
                                  'output_identity', return_value='sha256:output'),
                mock.patch.object(projections_module, 'diagnose_projection',
                                  return_value=failure),
                mock.patch.object(projections_module, '_retain_shared'),
            ):
                record = projections_module._reconcile_one(
                    session, declaration, 'sha256:current-input', {}, 'ambient')

            self.assertEqual(record['outcome'], 'deferred')
            self.assertEqual(record['gate_reason'], 'doctor-projection-failed')
            self.assertIsNone(record['health'])
            self.assertEqual(record['health_diagnostic'], diagnostic)
            self.assertEqual(target.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
