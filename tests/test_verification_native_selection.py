"""TEST-NATIVE: verification obligation discovery and cold vs incremental selection parity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from mncs_env import verification, workspace

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts" / "mncs-env"
WORKSPACE = Path(workspace.verify_registered_checkout(ROOT)["workspace_root"])
COMPILER_CHECKOUT = WORKSPACE / "mncs-compiler"

COHERENCE_STUB = """\
import json
import sys
from pathlib import Path


def main(argv):
    request = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    verdicts = []
    queue = []
    for item in request["obligations"]:
        if not item["evidence_present"]:
            verdicts.append({
                "identity": item["identity"],
                "status": "new_execution_required",
                "reason": "no_evidence",
                "deferred": False,
                "verdict_known": False,
                "verdict": "UNKNOWN",
                "evidence_id": "",
                "resolved_test_identities": [f"case:{item['identity']}"],
                "unresolved_count": 0,
            })
            queue.append(item["identity"])
            continue
        admitted = (
            bool(item["evidence"]["subject_fingerprint"])
            and item["evidence"]["subject_fingerprint"] == item["current"]["subject_fingerprint"]
        )
        if admitted:
            verdicts.append({
                "identity": item["identity"],
                "status": "current",
                "reason": "evidence_current",
                "deferred": False,
                "verdict_known": True,
                "verdict": item["evidence"]["verdict"],
                "evidence_id": item["evidence"]["evidence_id"],
                "resolved_test_identities": [],
                "unresolved_count": 0,
            })
        else:
            verdicts.append({
                "identity": item["identity"],
                "status": "stale",
                "reason": "input_changed",
                "deferred": False,
                "verdict_known": True,
                "verdict": item["evidence"]["verdict"],
                "evidence_id": item["evidence"]["evidence_id"],
                "resolved_test_identities": [f"case:{item['identity']}"],
                "unresolved_count": 0,
            })
            queue.append(item["identity"])
    result = {
        "schema_version": "mncs.test-verification-coherence/1",
        "verdicts": verdicts,
        "run_queue": queue[:request["max_executions"]],
        "summary": {
            "obligations": len(verdicts),
            "current": sum(1 for v in verdicts if v["status"] == "current"),
            "queued": len(queue),
            "deferred": max(0, len(queue) - request["max_executions"]),
            "failed": 0,
            "unknown": 0,
            "contradictory": 0,
            "unsupported": 0,
            "unresolved": 0,
            "excluded": 0,
        },
    }
    Path(argv[1]).write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
"""

TEST_STUB_TEMPLATE = """\
import json
import sys
from pathlib import Path

LOG_PATH = Path({log_path!r})


def main(argv):
    suite = Path(argv[0]).name
    out = Path(argv[argv.index("--result") + 1])
    with LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({{"suite": suite}}) + "\\n")
    document = {{
        "schema_version": "mncs.test-result/1",
        "verdict": "PASS",
        "classification": "passed",
        "failure_class": "none",
        "execution": {{
            "test_case_identities": [f"case:{{suite}}"],
            "inventory_identity": f"inv:{{suite}}",
            "run_identity": f"run:{{suite}}",
        }},
        "native_suite_summary": {{
            "verdict": "PASS",
            "total": 1,
            "passed": 1,
            "failed": 0,
        }},
        "tests": [
            {{"id": f"case:{{suite}}", "entry": suite, "verdict": "PASS", "status": "passed"}}
        ],
    }}
    out.write_text(json.dumps(document), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
"""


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
            "user.name=Verification Selection Test",
            "-c",
            "user.email=verify-selection@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        _git(repo, *argv)


def _run_cli(state_dir: Path, cwd: Path, *argv: str) -> tuple[int, dict]:
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI),
            "--state-dir",
            str(state_dir),
            "--persistence",
            "file",
            *argv,
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=180,
        env={"PATH": os.environ["PATH"], "HOME": str(state_dir.parent)},
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {"stderr": proc.stderr}
    return proc.returncode, payload


@pytest.mark.skipif(
    not (COMPILER_CHECKOUT / ".mncs" / "verification-obligations.json").is_file(),
    reason="sibling mncs-compiler checkout required",
)
def test_mncs_compiler_obligation_discovery_and_deferred_verdicts(tmp_path):
    inventory_path = COMPILER_CHECKOUT / ".mncs" / "verification-obligations.json"
    raw = json.loads(inventory_path.read_text(encoding="utf-8"))
    declared_ids = sorted(entry["identity"] for entry in raw["obligations"])

    obligations, invalid = verification.discover_obligations(
        WORKSPACE, {"mncs-compiler": COMPILER_CHECKOUT}
    )
    assert invalid == []
    assert [item["declaration"]["identity"] for item in obligations] == declared_ids
    assert len(obligations) == len(declared_ids) > 0

    # Run ordinary enter with max_executions: 0 in an isolated --state-dir so
    # shared Store state is never touched.
    state_dir = tmp_path / "isolated-state"
    rc, entered = _run_cli(
        state_dir,
        COMPILER_CHECKOUT,
        "enter",
        "--consumer",
        "test-native-discovery",
    )
    assert rc == 0, entered
    session_id = entered["session_id"]

    rc, inspected = _run_cli(
        state_dir, COMPILER_CHECKOUT, "verify", session_id, "--evidence"
    )
    assert rc == 0, inspected
    evidence = inspected["evidence"]
    assert evidence is not None
    assert evidence["invalid"] == []

    summary = evidence["summary"]
    assert summary["invalid"] == 0
    assert summary["executed"] == 0
    assert summary["current"] == 0
    assert summary["deferred"] > 0
    assert summary["deferred_verdict"] == "UNKNOWN"
    assert summary["next_operation"] == "verify"

    compiler_results = [
        row for row in evidence["results"] if row["repository"] == "mncs-compiler"
    ]
    assert sorted(row["obligation"] for row in compiler_results) == declared_ids

    deferred_rows = [row for row in compiler_results if row["outcome"] == "deferred"]
    assert len(deferred_rows) > 0
    for row in deferred_rows:
        assert row["deferred"] is True
        assert row["verdict"] == "UNKNOWN"
        assert row["outcome"] != "passed"


def test_cold_vs_incremental_selection_after_single_dependency_change(tmp_path):
    entry_root = tmp_path / "work" / "entry"
    entry_root.mkdir(parents=True)
    state_dir = tmp_path / "state"
    exec_log = tmp_path / "executions.jsonl"

    provider = entry_root / "fixture-test"
    (provider / ".mncs").mkdir(parents=True)
    (provider / "tools").mkdir(parents=True)
    (provider / "tools" / "coherence.py").write_text(COHERENCE_STUB, encoding="utf-8")
    (provider / "tools" / "run_suite.py").write_text(
        TEST_STUB_TEMPLATE.format(log_path=str(exec_log)), encoding="utf-8"
    )
    (provider / ".mncs" / "project.json").write_text(
        json.dumps(
            {
                "schema_version": "mncs-family.repository-manifest/v0alpha1",
                "repository": "fixture-test",
                "contracts": {"provides": []},
            }
        ),
        encoding="utf-8",
    )
    (provider / "family-semantic-contracts-v1.json").write_text(
        json.dumps(
            {
                "schema_version": "commons.mncs.semantic-contract-declarations/v1",
                "repository_id": "fixture-test",
                "revision": "1",
                "provides": [
                    {
                        "contract_identity": "mncs.test-verification-coherence/1",
                        "contract_revision": "1",
                        "canonical_entrypoint": "fixture-coherence",
                        "status": "native_canonical",
                        "invocation": {"kind": "python", "path": "tools/coherence.py"},
                    },
                    {
                        "contract_identity": "mncs.test-result/1",
                        "contract_revision": "1",
                        "canonical_entrypoint": "fixture-test",
                        "status": "native_canonical",
                        "invocation": {"kind": "python", "path": "tools/run_suite.py"},
                    },
                ],
                "consumes": [],
            }
        ),
        encoding="utf-8",
    )
    _git_init(provider)

    target = entry_root / "target-repo"
    (target / ".mncs").mkdir(parents=True)
    (target / "src").mkdir(parents=True)
    (target / "tests").mkdir(parents=True)
    (target / "src" / "shared.mncs").write_text("mncs 0.18;\nmodule fixture.shared;\n", encoding="utf-8")
    (target / "src" / "alpha.mncs").write_text("mncs 0.18;\nmodule fixture.alpha;\n", encoding="utf-8")
    (target / "src" / "beta.mncs").write_text("mncs 0.18;\nmodule fixture.beta;\n", encoding="utf-8")
    (target / "src" / "isolated.mncs").write_text("mncs 0.18;\nmodule fixture.isolated;\n", encoding="utf-8")
    for suite_name in ("suite_alpha.mncs", "suite_beta.mncs", "suite_isolated.mncs"):
        (target / "tests" / suite_name).write_text(
            f"mncs 0.18;\nmodule fixture.{suite_name[:-5]};\n", encoding="utf-8"
        )
    (target / ".mncs" / "project.json").write_text(
        json.dumps(
            {
                "schema_version": "mncs-family.repository-manifest/v0alpha1",
                "repository": "target-repo",
                "verification": {"obligation_inventory": ".mncs/obligations.json"},
                "contracts": {"provides": []},
            }
        ),
        encoding="utf-8",
    )
    obligations = [
        {
            "identity": "fixture.suite-alpha",
            "title": "Alpha suite",
            "lifecycle": "permanent",
            "scope": "repository_canonical",
            "invalidation_dependencies": [
                "src/shared.mncs",
                "src/alpha.mncs",
                "tests/suite_alpha.mncs",
            ],
            "executor": {
                "provider": "fixture-test",
                "kind": "native_first_class_test",
                "entrypoint": "fixture run",
                "source_paths": ["tests/suite_alpha.mncs"],
                "library_paths": [],
                "declaration_identities": ["*"],
                "verifier_identity": "fixture-runner/0.1",
            },
        },
        {
            "identity": "fixture.suite-beta",
            "title": "Beta suite",
            "lifecycle": "permanent",
            "scope": "repository_canonical",
            "invalidation_dependencies": [
                "src/shared.mncs",
                "src/beta.mncs",
                "tests/suite_beta.mncs",
            ],
            "executor": {
                "provider": "fixture-test",
                "kind": "native_first_class_test",
                "entrypoint": "fixture run",
                "source_paths": ["tests/suite_beta.mncs"],
                "library_paths": [],
                "declaration_identities": ["*"],
                "verifier_identity": "fixture-runner/0.1",
            },
        },
        {
            "identity": "fixture.suite-isolated",
            "title": "Isolated suite",
            "lifecycle": "permanent",
            "scope": "repository_canonical",
            "invalidation_dependencies": [
                "src/isolated.mncs",
                "tests/suite_isolated.mncs",
            ],
            "executor": {
                "provider": "fixture-test",
                "kind": "native_first_class_test",
                "entrypoint": "fixture run",
                "source_paths": ["tests/suite_isolated.mncs"],
                "library_paths": [],
                "declaration_identities": ["*"],
                "verifier_identity": "fixture-runner/0.1",
            },
        },
    ]
    (target / ".mncs" / "obligations.json").write_text(
        json.dumps(
            {
                "schema_version": "mncs-family.verification-obligation-inventory/v1",
                "repository": "target-repo",
                "revision": 1,
                "obligations": obligations,
            }
        ),
        encoding="utf-8",
    )
    _git_init(target)

    (entry_root / ".mncs").mkdir(parents=True)
    (entry_root / ".mncs" / "environment.json").write_text(
        json.dumps(
            {
                "name": "fixture-incremental-selection",
                "workspace_root": "..",
                "workspace_scope": {
                    "kind": "workspace",
                    "repositories": ["fixture-test", "target-repo"],
                },
                "required_capabilities": [
                    "mncs.test-verification-coherence/1",
                    "mncs.test-result/1",
                ],
                "verification": {"max_executions": 0},
                "intent": {"goal": "verify incremental selection", "repositories": []},
            }
        ),
        encoding="utf-8",
    )

    def executed_suites() -> list[str]:
        if not exec_log.is_file():
            return []
        return [
            json.loads(line)["suite"]
            for line in exec_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # 1. Cold enter with max_executions: 0 leaves all 3 deferred with UNKNOWN verdict.
    rc, cold_enter = _run_cli(state_dir, entry_root, "enter", "--consumer", "inc-sel")
    assert rc == 0, cold_enter
    session_id = cold_enter["session_id"]
    cold_summary = cold_enter["verification"]["summary"]
    assert cold_summary["obligations"] == 3
    assert cold_summary["executed"] == 0
    assert cold_summary["current"] == 0
    assert cold_summary["deferred"] == 3
    assert cold_summary["deferred_verdict"] == "UNKNOWN"
    assert executed_suites() == []

    # 2. Cold explicit verify executes all 3 suites.
    rc, cold_verify = _run_cli(state_dir, entry_root, "verify", session_id)
    assert rc == 0, cold_verify
    assert cold_verify["reused"] is False
    assert cold_verify["summary"]["executed"] == 3
    assert cold_verify["summary"]["current"] == 3
    assert cold_verify["summary"]["deferred"] == 0
    assert sorted(executed_suites()) == [
        "suite_alpha.mncs",
        "suite_beta.mncs",
        "suite_isolated.mncs",
    ]

    # 3. Change ONE dependency (src/alpha.mncs): only fixture.suite-alpha becomes stale.
    exec_log.unlink()
    (target / "src" / "alpha.mncs").write_text(
        "mncs 0.18;\nmodule fixture.alpha;\n// single-dependency edit\n",
        encoding="utf-8",
    )
    rc, obs_after_alpha = _run_cli(state_dir, entry_root, "enter", "--consumer", "inc-sel")
    assert rc == 0, obs_after_alpha
    obs_summary = obs_after_alpha["verification"]["summary"]
    assert obs_summary["executed"] == 0
    assert obs_summary["current"] == 2
    assert obs_summary["deferred"] == 1
    assert obs_summary["deferred_verdict"] == "UNKNOWN"

    rc, ev_after_alpha = _run_cli(
        state_dir, entry_root, "verify", session_id, "--evidence"
    )
    assert rc == 0, ev_after_alpha
    by_id = {row["obligation"]: row for row in ev_after_alpha["evidence"]["results"]}
    assert by_id["fixture.suite-alpha"]["status"] == "stale"
    assert by_id["fixture.suite-alpha"]["outcome"] == "deferred"
    assert by_id["fixture.suite-alpha"]["verdict"] == "UNKNOWN"
    assert by_id["fixture.suite-beta"]["status"] == "current"
    assert by_id["fixture.suite-beta"]["outcome"] == "passed"
    assert by_id["fixture.suite-isolated"]["status"] == "current"
    assert by_id["fixture.suite-isolated"]["outcome"] == "passed"

    # 4. Explicit verify executes ONLY the single stale suite; unaffected suites stay reused.
    rc, inc_verify_alpha = _run_cli(state_dir, entry_root, "verify", session_id)
    assert rc == 0, inc_verify_alpha
    assert inc_verify_alpha["reused"] is False
    assert inc_verify_alpha["summary"]["executed"] == 1
    assert inc_verify_alpha["summary"]["current"] == 3
    assert inc_verify_alpha["summary"]["deferred"] == 0
    assert executed_suites() == ["suite_alpha.mncs"]

    # 5. Change shared dependency (src/shared.mncs): alpha + beta become stale, isolated stays current.
    exec_log.unlink()
    (target / "src" / "shared.mncs").write_text(
        "mncs 0.18;\nmodule fixture.shared;\n// shared-dependency edit\n",
        encoding="utf-8",
    )
    rc, inc_verify_shared = _run_cli(state_dir, entry_root, "verify", session_id)
    assert rc == 0, inc_verify_shared
    assert inc_verify_shared["summary"]["executed"] == 2
    assert inc_verify_shared["summary"]["current"] == 3
    assert inc_verify_shared["summary"]["deferred"] == 0
    assert sorted(executed_suites()) == ["suite_alpha.mncs", "suite_beta.mncs"]
