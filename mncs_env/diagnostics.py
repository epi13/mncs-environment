"""Ambient diagnostic coherence: keep failure explanations current while agents work.

This module composes provider-owned debugger semantics; it owns no trace
semantics, no provenance, no replay, no minimization, and no source-map
semantics. On every environment entry it observes structured verification
FAILs, establishes a stable diagnostic identity per failed subject, asks
the native diagnostic policy which failures already have sufficient
witness evidence and which need a bounded capture, runs queued captures
through the bound debugger capability, records identity-bound witnesses,
and stays quiet when there is nothing to explain.

Policy lives in `mncs.debug.diagnostic_coherence` (current / capture /
extend / defer / unsupported / escalate). This file transports facts to
that policy and carries out admitted effects: provider invocation and
evidence recording. Diagnostics never changes a test verdict: a FAIL
stays FAIL however good the witness becomes, and a diagnostic UNKNOWN
never reinterprets the test result.

Capture executes provider code against the failing subject under the
`verify` effect: coordination conflicts defer capture with their required
next step, while policy denials remain denials. Dirt is the subject rather
than a bar, writes stay within session scratch, and the subject must be
identical before and after the run or the witness is rejected. Nothing here
seizes claims or touches sessions it does not own.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import evidence_store
from . import verification as verification_module
from .identity import digest_hex

SCHEMA = "mncs.environment.diagnostics/1"
COHERENCE_REQUEST_SCHEMA = "mncs.debug-diagnostic-coherence-request/1"
COHERENCE_RESULT_SCHEMA = "mncs.debug-diagnostic-coherence/1"
EVIDENCE_SCHEMA = "mncs.session-evidence/1"
MAX_HISTORY = 10
MAX_FAILURES = 32
MAX_IDENTITY_BYTES = 1024
MAX_CAPSULE_IDS = 8
COHERENCE_CAPABILITY = "mncs.debug-diagnostic-coherence/1"
DEBUG_CAPABILITY = "mncs.debugger/1"
TEST_CAPABILITY = "mncs.test-result/1"
COMPILER_DIAGNOSIS_CAPABILITY = "mncs-compiler:selected-callable-diagnosis"
COMPILER_DIAGNOSIS_SCHEMA = "mncs.compiler.selected-callable-diagnosis/1"
SIBLING_INVESTIGATION_CAPABILITIES = (
    ("mncs-language-service", ("mncs-language-service:resident-status",)),
    ("mncs-doctor", ("mncs-doctor:compiler-vm-health", "mncs-doctor:repository-diagnostics")),
    ("mncs-debug", ("mncs-debug:debugger", DEBUG_CAPABILITY)),
)
DEFAULT_MAX_CAPTURES = 4
CAPTURE_TIMEOUT_SECONDS = 300
DEPTHS = ("minimal", "standard", "deep")

#: Transport capture bounds per depth. Which depth admits which operation
#: is native policy (`mncs.debug.diagnostic_coherence`); these numbers
#: bound the provider invocation the host performs for an admitted step.
DEPTH_BOUNDS = {
    "minimal": {"capture": "failure-only", "max_events": 64,
                "max_values": 128, "max_value_bytes": 4096},
    "standard": {"capture": "bounded", "max_events": 256,
                 "max_values": 512, "max_value_bytes": 8192},
    "deep": {"capture": "bounded", "max_events": 512,
             "max_values": 2048, "max_value_bytes": 65536},
}

#: Witness outcome classes that count as unusable captures. A witness the
#: debugger could not produce for harness reasons is not diagnostic
#: knowledge: it is retained in artifacts but never recorded as evidence,
#: and the epoch stays uncached so the next pass re-observes.
BROKEN_WITNESS_CLASSES = {"infrastructure_failure"}

#: Verification failure kinds projected onto the native diagnostic
#: vocabulary. The host normalizes literals; only the native policy
#: decides which classes the debugger may capture.
KIND_TO_CLASS = {
    "assertion": "test_failure",
    "setup": "test_failure",
    "runtime": "runtime_failure",
    "compile": "compile_failure",
    "timeout": "timeout",
    "unsupported": "unsupported",
    "infrastructure": "infrastructure_failure",
}
CLASSIFICATION_TO_CLASS = {
    "test_failure": "test_failure",
    "failed": "test_failure",
    "compile_failure": "compile_failure",
    "infrastructure_failure": "infrastructure_failure",
    "invalid_invocation": "invalid_request",
    "unsupported": "unsupported",
}
FAILURE_CLASS_TO_CLASS = {
    "none": "test_failure",
    "compile": "compile_failure",
    "infrastructure": "infrastructure_failure",
    "selection": "unsupported",
    "backend": "unsupported",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _artifact_directory(session, *parts: str) -> Path:
    state_root = session.store.state_dir.resolve()
    path = (state_root / "sessions" / session.session_id
            / "diagnostic-artifacts" / Path(*parts)).resolve()
    if not path.is_relative_to(state_root):
        raise ValueError("diagnostic artifact path escapes the state root")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _workspace_root(session) -> Path | None:
    root = session.snapshot.get("workspace", {}).get("root")
    if not root:
        return None
    path = Path(root)
    return path if path.is_dir() else None


def _state_rows(session) -> dict[str, dict[str, Any]]:
    rows = session.snapshot.get("diagnostic_state")
    return dict(rows) if isinstance(rows, dict) else {}


def _verification_rows(session) -> dict[str, dict[str, Any]]:
    rows = session.snapshot.get("verification_state")
    return dict(rows) if isinstance(rows, dict) else {}


def _run_result(session, run_tag: str) -> dict[str, Any] | None:
    """Load a retained test-result document, or None when absent."""
    if not run_tag or "/" in run_tag or run_tag.startswith("."):
        return None
    state_root = session.store.state_dir.resolve()
    path = (state_root / "sessions" / session.session_id
            / "verification-artifacts" / "runs" / run_tag / "result.json")
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(state_root):
            return None
        document = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _file_sha(path: str) -> str:
    try:
        candidate = Path(path)
        if not candidate.is_file():
            return ""
        import hashlib
        return "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest()
    except OSError:
        return ""


def _failure_class(entry: dict[str, Any], document: dict[str, Any]) -> str:
    """Project verification failure vocabulary onto diagnostic classes."""
    native = entry.get("native_result")
    if isinstance(native, dict):
        kind = str(native.get("failure_kind", "")).lower().replace("_", "")
        normalized = {"nofailure": "", "assertion": "assertion",
                      "setup": "setup", "runtime": "runtime",
                      "compile": "compile", "timeout": "timeout",
                      "unsupported": "unsupported",
                      "infrastructure": "infrastructure"}.get(kind, "")
        if normalized and normalized in KIND_TO_CLASS:
            return KIND_TO_CLASS[normalized]
    classification = str(document.get("classification", "")).lower()
    if classification in CLASSIFICATION_TO_CLASS:
        return CLASSIFICATION_TO_CLASS[classification]
    failure_class = str(document.get("failure_class", "")).lower()
    if failure_class in FAILURE_CLASS_TO_CLASS:
        return FAILURE_CLASS_TO_CLASS[failure_class]
    return "unsupported"


def _test_entry(document: dict[str, Any], test_id: str) -> dict[str, Any] | None:
    tests = document.get("tests")
    if not isinstance(tests, list):
        return None
    for item in tests:
        if not isinstance(item, dict):
            continue
        if item.get("id") == test_id or item.get("entry") == test_id:
            return item
    return None


def _subject_sha(document: dict[str, Any], entry: dict[str, Any]) -> str:
    """Bind the exact failing source content, or empty when unmeasurable."""
    source = entry.get("source")
    if not isinstance(source, str) or not source:
        return ""
    provenance = document.get("provenance")
    if isinstance(provenance, dict):
        attested = provenance.get("source")
        if (isinstance(attested, dict) and attested.get("path") == source
                and isinstance(attested.get("sha256"), str)
                and attested["sha256"]):
            return "sha256:" + attested["sha256"]
    return _file_sha(source)


def observe_failures(session, rows: dict[str, dict[str, Any]],
                     depth: str,
                     obligations: dict[str, dict[str, Any]] | None = None
                     ) -> tuple[list[dict[str, Any]], int]:
    """Build stable failure views for every recorded verification FAIL.

    Returns (failures, observed_count). Only FAIL verdicts are failures;
    UNKNOWN rows are not debuggable product failures and stay out.
    """
    toolchain = verification_module.toolchain_identity(session)
    index = obligations or {}
    failures: list[dict[str, Any]] = []
    observed = 0
    for obligation in sorted(rows):
        row = rows[obligation]
        if not isinstance(row, dict) or row.get("verdict") != "FAIL":
            continue
        if obligations is not None and obligation not in index:
            # The obligation is no longer declared (removed inventory
            # or unreadable manifest). Its lingering row is history,
            # not a live failure; the inventory signal itself owns it.
            continue
        repository = str((index.get(obligation) or {}).get("repository", ""))
        document = _run_result(session, str(row.get("run_tag", "")))
        for failed in row.get("failed_test_ids") or []:
            if not isinstance(failed, dict):
                continue
            test_id = str(failed.get("id", "?"))
            observed += 1
            entry = _test_entry(document, test_id) if document else None
            if entry is None:
                failures.append({
                    "failure_key": f"{obligation}::{test_id}"[:MAX_IDENTITY_BYTES],
                    "failure_class": "test_failure",
                    "subject_sha": "", "request_digest": "",
                    "toolchain_identity": toolchain,
                    "has_source": False, "has_request": False,
                    "has_source_binding": False,
                    "provider_available": False,
                    "requested_depth": depth,
                    "evidence_present": False,
                    "evidence": _empty_evidence(),
                    "context": {"obligation": obligation,
                                "repository": repository,
                                "test_id": test_id,
                                "result_missing": True},
                })
                continue
            sha = _subject_sha(document or {}, entry)
            request = entry.get("request")
            request_digest = (digest_hex({"request": request})
                              if isinstance(request, dict) and request else "")
            span = entry.get("source_span")
            failures.append({
                "failure_key": f"{obligation}::{test_id}"[:MAX_IDENTITY_BYTES],
                "failure_class": _failure_class(entry, document or {}),
                "subject_sha": sha,
                "request_digest": request_digest,
                "toolchain_identity": toolchain,
                "has_source": bool(sha),
                "has_request": bool(request_digest),
                "has_source_binding": isinstance(span, dict) and bool(span),
                "provider_available": False,
                "requested_depth": depth,
                "evidence_present": False,
                "evidence": _empty_evidence(),
                "context": {"obligation": obligation,
                            "repository": repository,
                            "test_id": test_id,
                            "source": entry.get("source", ""),
                            "source_span": span if isinstance(span, dict) else {},
                            "run_tag": str(row.get("run_tag", ""))},
            })
    failures.sort(key=lambda item: str(item["failure_key"]))
    return failures[:MAX_FAILURES], observed


def _empty_evidence() -> dict[str, Any]:
    return {"failure_key": "", "subject_sha": "", "request_digest": "",
            "toolchain_identity": "", "depth": "minimal",
            "witness_ref": "", "capture_complete": False}


def _coherence_request(session, failures: list[dict[str, Any]],
                       rows: dict[str, dict[str, Any]],
                       max_captures: int, provider_available: bool
                       ) -> dict[str, Any]:
    items = []
    for item in failures:
        recorded = (rows.get(str(item["failure_key"])) or {}).get("evidence")
        evidence = _empty_evidence()
        if isinstance(recorded, dict):
            for key in evidence:
                if key in recorded:
                    evidence[key] = recorded[key]
        request_item = {key: item[key] for key in
                        ("failure_key", "failure_class", "subject_sha",
                         "request_digest", "toolchain_identity", "has_source",
                         "has_request", "has_source_binding",
                         "requested_depth")}
        request_item["provider_available"] = provider_available
        request_item["evidence_present"] = isinstance(recorded, dict)
        request_item["evidence"] = evidence
        items.append(request_item)
    return {"schema_version": COHERENCE_REQUEST_SCHEMA,
            "max_captures": max_captures, "failures": items}


def request_coherence(session, request: dict[str, Any]) -> dict[str, Any] | None:
    """Invoke the native diagnostic policy through its bound capability."""
    try:
        directory = _artifact_directory(session, "coherence")
    except (OSError, ValueError):
        return None
    tag = digest_hex({"at": utcnow(), "request": request})[:12]
    workdir = directory / tag
    # run-app defaults its compiled-artifact cache beside the provider
    # descriptor; pin it into session state so ambient diagnostics never
    # write into a provider checkout.
    cache = _artifact_directory(session, "cache")
    try:
        workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        (workdir / "request.json").write_text(
            json.dumps(request, sort_keys=True), encoding="utf-8")
        result = session.invoke(
            COHERENCE_CAPABILITY, ["request.json", "result.json"],
            cwd=str(workdir), timeout_seconds=180,
            env={"MNCS_NATIVE_APPLICATION_CACHE_DIR": str(cache)})
    except Exception:
        return None
    if not isinstance(result, dict) or result.get("status") != "ok":
        return None
    try:
        verdicts = json.loads((workdir / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(verdicts, dict):
        return None
    if verdicts.get("schema_version") != COHERENCE_RESULT_SCHEMA:
        return None
    return verdicts


def _obligation_index(workspace_root: Path) -> dict[str, dict[str, Any]]:
    """Map obligation identity to its live declaration and checkout."""
    try:
        obligations, _invalid = verification_module.discover_obligations(workspace_root)
    except Exception:
        return {}
    index = {}
    for item in obligations:
        declaration = item.get("declaration") or {}
        identity = declaration.get("identity")
        if isinstance(identity, str) and identity:
            index[identity] = item
    return index


def _capture_libraries(session, obligation: dict[str, Any]) -> list[str]:
    """Library roots for re-execution: declared roots plus the test
    provider's adapter-contributed roots, all provider-owned."""
    roots: list[str] = []
    checkout = Path(str(obligation.get("checkout", "")))
    executor = (obligation.get("declaration") or {}).get("executor") or {}
    for library in executor.get("library_paths") or []:
        if not isinstance(library, str) or not library:
            continue
        candidate = (checkout / library).resolve()
        if candidate.is_dir():
            roots.append(str(candidate))
    binding = verification_module.session_binding(session, TEST_CAPABILITY)
    if binding is not None:
        for root in (binding.get("provenance") or {}).get("adapter_library_paths") or []:
            if isinstance(root, str) and Path(root).is_dir() and root not in roots:
                roots.append(root)
    return roots


def _subject_authorized(
    session, repository: str, checkout: str,
) -> tuple[bool, str | dict[str, Any]]:
    """Verify-effect check against the subject checkout.

    Coordination deferrals remain distinct from policy denials; the
    subject's own dirt and branch are the diagnostic subject, never a bar.
    """
    if not repository or not checkout:
        return False, "subject-unresolvable"
    try:
        verdict = session.check(action="verify", target=repository,
                                scope={"kind": "worktree", "checkout": checkout})
    except Exception as error:
        return False, f"authority-error:{type(error).__name__}"
    if verdict.get("verdict") != "allow":
        reason = str(verdict.get("reason", verdict.get("verdict", "denied")))
        if (verdict.get("verdict") == "defer"
                and verdict.get("decision_domain") == "coordination"):
            coordination: dict[str, Any] = {
                "kind": "coordination-deferred",
                "reason": reason,
            }
            for key in (
                "required_coordination", "coordination_status", "next_step",
            ):
                value = verdict.get(key)
                if isinstance(value, str) and value and len(value) <= 160:
                    coordination[key] = value
            reference = verdict.get("event_reference")
            if (isinstance(reference, dict)
                    and isinstance(reference.get("identity"), str)
                    and 0 < len(reference["identity"]) <= 160
                    and type(reference.get("sequence")) is int
                    and reference["sequence"] > 0
                    and reference.get("type") == "authority.coordination-deferred"):
                coordination["authority_event_reference"] = {
                    "identity": reference["identity"],
                    "sequence": reference["sequence"],
                    "type": reference["type"],
                }
            return False, coordination
        return False, reason
    return True, ""


def _witness_usable(witness: dict[str, Any]) -> tuple[bool, str]:
    """Decide whether a captured witness is diagnostic knowledge.

    The witness must parse with stable identities and a non-broken
    outcome. Harness breakage is retained in artifacts but never
    recorded as evidence.
    """
    if not isinstance(witness.get("witness_id"), str) or not witness["witness_id"]:
        return False, "witness-unidentified"
    if not isinstance(witness.get("execution_identity"), str) or not witness["execution_identity"]:
        return False, "witness-unidentified"
    outcome = witness.get("outcome")
    if not isinstance(outcome, dict):
        return False, "witness-outcome-missing"
    failure_class = str(outcome.get("failure_class", ""))
    if not failure_class:
        return False, "witness-outcome-missing"
    if failure_class in BROKEN_WITNESS_CLASSES:
        return False, f"witness-broken:{failure_class}"
    return True, ""


def capture_witness(session, failure: dict[str, Any], obligation: dict[str, Any],
                    depth: str, capture_tag: str
                    ) -> tuple[dict[str, Any] | None, str | dict[str, Any] | None]:
    """Run one admitted capture; return (witness, applicability-problem)."""
    context = failure.get("context") or {}
    checkout = Path(str(obligation.get("checkout", "")))
    run_tag = str(context.get("run_tag", ""))
    if not run_tag or not checkout.is_dir():
        return None, "subject-unresolvable"
    state_root = session.store.state_dir.resolve()
    result_path = (state_root / "sessions" / session.session_id
                   / "verification-artifacts" / "runs" / run_tag / "result.json")
    try:
        resolved_result = result_path.resolve()
        if not resolved_result.is_relative_to(state_root) or not resolved_result.is_file():
            return None, "result-unreadable"
    except OSError:
        return None, "result-unreadable"
    repository = str(context.get("repository", "") or obligation.get("repository", ""))
    allowed, reason = _subject_authorized(session, repository, str(checkout.resolve()))
    if not allowed:
        if isinstance(reason, dict):
            return None, reason
        return None, f"authority-denied:{reason}"
    bounds = DEPTH_BOUNDS.get(depth, DEPTH_BOUNDS["minimal"])
    before_head = verification_module.repo_revision(checkout)
    before_dirty = verification_module.dirty_content_digest(checkout)
    try:
        directory = _artifact_directory(session, "captures", capture_tag)
        cache = _artifact_directory(session, "cache")
    except (OSError, ValueError):
        return None, "artifact-unwritable"
    argv = ["import-test", str(resolved_result),
           "--test-id", str(context.get("test_id", "")),
           "--capture", str(bounds["capture"]),
           "--max-events", str(bounds["max_events"]),
           "--max-values", str(bounds["max_values"]),
           "--max-value-bytes", str(bounds["max_value_bytes"]),
           "--cwd", str(directory),
           "--output", "witness.json"]
    for root in _capture_libraries(session, obligation):
        argv.extend(["--library", root])
    try:
        result = session.invoke(
            DEBUG_CAPABILITY, argv, cwd=str(directory),
            timeout_seconds=CAPTURE_TIMEOUT_SECONDS,
            env={"MNCS_NATIVE_APPLICATION_CACHE_DIR": str(cache)})
    except Exception as error:
        return None, f"transport-error:{type(error).__name__}"
    status = result.get("status") if isinstance(result, dict) else None
    if status in ("timeout", "transport-error", "pending-escalation"):
        return None, f"transport-failed:{status}"
    if status not in ("ok", "failed"):
        return None, f"transport-failed:{status}"
    try:
        witness = json.loads((directory / "witness.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        detail = (result.get("stderr") or result.get("stdout") or "")[:500]
        return None, f"witness-unreadable:{detail or result.get('status')}"
    if not isinstance(witness, dict):
        return None, "witness-invalid"
    usable, problem = _witness_usable(witness)
    if not usable:
        return None, problem
    fresh_head = verification_module.repo_revision(checkout)
    fresh_dirty = verification_module.dirty_content_digest(checkout)
    if (fresh_head != before_head or fresh_dirty != before_dirty):
        return None, "state-changed-during-capture"
    return witness, None


def _compiler_checkout(session) -> Path | None:
    """Locate the selected mncs-compiler checkout for this session, if any."""
    binding = verification_module.session_binding(session, COMPILER_DIAGNOSIS_CAPABILITY)
    if isinstance(binding, dict):
        prov_root = binding.get("provider_root")
        if isinstance(prov_root, str) and Path(prov_root).is_dir():
            return Path(prov_root)
        prov = binding.get("provenance") or {}
        checkout = prov.get("checkout")
        if isinstance(checkout, dict) and isinstance(checkout.get("path"), str) and Path(checkout["path"]).is_dir():
            return Path(checkout["path"])
        if isinstance(checkout, str) and Path(checkout).is_dir():
            return Path(checkout)
    workspace = session.snapshot.get("workspace") or {}
    working = workspace.get("working_checkout") or {}
    if working.get("repository") == "mncs-compiler" and isinstance(working.get("path"), str):
        p = Path(working["path"])
        if p.is_dir():
            return p
    for proj in workspace.get("projects") or []:
        if isinstance(proj, dict) and proj.get("repository") == "mncs-compiler":
            raw = proj.get("path")
            if isinstance(raw, str):
                p = Path(raw)
                if p.is_dir():
                    return p
    return None


def _sibling_provider_statuses(session) -> dict[str, str]:
    statuses: dict[str, str] = {}
    for repo_name, caps in SIBLING_INVESTIGATION_CAPABILITIES:
        state = "unbound"
        for cap in caps:
            binding = verification_module.session_binding(session, cap)
            if binding is not None:
                avail = str((binding.get("availability") or {}).get("status", "unknown"))
                if avail == "available":
                    state = "available"
                    break
                state = avail
        statuses[repo_name] = state
    return statuses


def _compiler_investigation_epoch(session) -> dict[str, Any] | None:
    binding = verification_module.session_binding(session, COMPILER_DIAGNOSIS_CAPABILITY)
    if binding is None:
        return None
    avail = str((binding.get("availability") or {}).get("status", "unknown"))
    checkout = _compiler_checkout(session)
    if checkout is None:
        return {
            "binding_status": avail,
            "checkout": None,
            "siblings": _sibling_provider_statuses(session),
        }
    cache_path = checkout / ".mncs/cache/selected-callable-diagnosis.json"
    covered_sources: dict[str, str] = {}
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            src_digests = ((cached.get("invalidation") or {}).get("inputs") or {}).get("source_digests") or {}
            if isinstance(src_digests, dict):
                for rel_src in sorted(src_digests)[:32]:
                    p = Path(rel_src)
                    full = p if p.is_absolute() else (checkout / p)
                    covered_sources[rel_src] = _file_sha(str(full))
        except (OSError, ValueError):
            pass
    return {
        "binding_status": avail,
        "checkout": str(checkout),
        "head": verification_module.repo_revision(checkout),
        "emitter_sha": _file_sha(str(checkout / "src/compiler/vm_emit.mncs")),
        "decl_sha": _file_sha(str(checkout / "src/compiler/decl.mncs")),
        "matrix_sha": _file_sha(str(checkout / "evidence/SELF-HOST-MATRIX.json")),
        "cache_sha": _file_sha(str(cache_path)),
        "comparison_cache_sha": _file_sha(str(checkout / ".mncs/cache/self-hosted-comparison-cache.json")),
        "covered_sources": covered_sources,
        "siblings": _sibling_provider_statuses(session),
    }


def _compact_compiler_investigation(
    doc: dict[str, Any], *, reused: bool = False,
) -> dict[str, Any]:
    """Bounded inline capsule (<~1.2 KiB) for ordinary entry & session re-entry."""
    prov = doc.get("compiler_provenance") if isinstance(doc.get("compiler_provenance"), dict) else {}
    boot = doc.get("bootstrap_status") if isinstance(doc.get("bootstrap_status"), dict) else {}
    diag = doc.get("diagnosis") if isinstance(doc.get("diagnosis"), dict) else None
    providers = doc.get("providers") if isinstance(doc.get("providers"), dict) else {}
    meas = doc.get("measurements") if isinstance(doc.get("measurements"), dict) else {}

    owner = prov.get("owner") if isinstance(prov.get("owner"), dict) else {}
    owner_str = (
        f"{owner.get('repository')}:{owner.get('component')}"
        if owner.get("repository") and owner.get("component")
        else str(prov.get("compiler_repository") or "mncs-compiler")
    )
    matrix_obj = boot.get("self_host_matrix") if isinstance(boot.get("self_host_matrix"), dict) else {}
    supp_obj = boot.get("supporting_evidence") if isinstance(boot.get("supporting_evidence"), dict) else {}
    missing_rebuild = boot.get("missing_rebuild_evidence")
    missing_count = len(missing_rebuild) if isinstance(missing_rebuild, list) else 0

    capsule: dict[str, Any] = {
        "status": str(doc.get("status") or "unknown"),
        "freshness": str(doc.get("freshness") or "unknown"),
        "reused": bool(reused or doc.get("reused")),
        "delivery_completeness": str(doc.get("delivery_completeness") or "partial"),
        "unavailable_providers": list(doc.get("unavailable_providers") or [])[:8],
        "provenance": {
            "compiler": str(prov.get("compiler") or ""),
            "revision": str(prov.get("compiler_revision") or "")[:12],
            "target": prov.get("selected_target"),
            "specialization": prov.get("selected_specialization"),
            "last_completed_phase": prov.get("last_completed_phase"),
            "failing_phase": prov.get("failing_phase"),
            "owner": owner_str,
        },
        "bootstrap": {
            "stage1_to_stage2_rebuild": str(boot.get("stage1_to_stage2_rebuild") or "UNKNOWN"),
            "stage1_claimed": bool(boot.get("stage1_claimed", False)),
            "stage2_claimed": bool(boot.get("stage2_claimed", False)),
            "matrix": matrix_obj.get("path"),
            "supporting_evidence": supp_obj.get("path"),
            "missing_rebuild_evidence_count": missing_count,
        },
    }
    vgens = boot.get("verified_fixed_point_generations")
    latest_gen = boot.get("latest_verified_self_hosted_generation")
    pf = boot.get("production_family_parity")
    sh_comp = boot.get("self_hosted_comparison")
    mp = boot.get("module_capacity_pressure")
    if any(isinstance(x, (dict, list)) for x in (vgens, latest_gen, pf, sh_comp, mp)):
        verified_count = (
            sum(1 for g in vgens if isinstance(g, dict) and g.get("digest_verified"))
            if isinstance(vgens, list) else 0
        )
        sel_gen = None
        if isinstance(pf, dict) and pf.get("selected_conformance_generation"):
            sel_gen = pf.get("selected_conformance_generation")
        elif isinstance(latest_gen, dict):
            sel_gen = latest_gen.get("generation")
        pf_disc = pf.get("outstanding_discrepancies", []) if isinstance(pf, dict) else []
        disc_targets = [
            str(d.get("target")) for d in pf_disc if isinstance(d, dict) and d.get("target")
        ][:6]
        high_mod = mp.get("highest_pressure_module") if isinstance(mp, dict) else None
        cap_compact = None
        if isinstance(high_mod, dict):
            cap_compact = {
                "module": high_mod.get("module_file"),
                "pages": high_mod.get("pages_1024"),
                "ceiling": high_mod.get("per_module_ceiling"),
                "headroom": high_mod.get("headroom_pages"),
                "level": high_mod.get("pressure_level"),
            }
        sh_summary: dict[str, Any] = {
            "generation": sel_gen,
            "verified_generations": verified_count,
            "digest_verified": bool(
                (isinstance(latest_gen, dict) and latest_gen.get("digest_verified"))
                or (isinstance(pf, dict) and pf.get("digest_verified"))
            ),
            "parity_targets": len(pf.get("coverage") or {}) if isinstance(pf, dict) else 0,
            "outstanding_discrepancies": disc_targets,
            "canonical_promotion_claimed": bool(
                pf.get("canonical_compiler_promotion_claimed", False) if isinstance(pf, dict) else False
            ),
        }
        if isinstance(pf, dict):
            pmc = pf.get("production_module_coverage")
            if isinstance(pmc, dict):
                by_repo = pmc.get("behaviorally_verified_by_repository") or pmc.get("cumulative_behaviorally_verified_by_repository")
                if isinstance(by_repo, dict) and by_repo:
                    sh_summary["production_coverage_by_repo"] = by_repo
                if pmc.get("cumulative_behaviorally_verified_modules") is not None:
                    sh_summary["verified_modules"] = int(pmc["cumulative_behaviorally_verified_modules"])
                if pmc.get("workspace_total_production_modules") is not None:
                    sh_summary["total_modules"] = int(pmc["workspace_total_production_modules"])
            pending_corr = pf.get("accumulated_compiler_corrections_since_latest_generation")
            if isinstance(pending_corr, list) and pending_corr:
                sh_summary["candidate_corrections_pending"] = [str(c) for c in pending_corr[:8]]
            gen4 = pf.get("gen4_readiness")
            if isinstance(gen4, dict):
                sh_summary["gen4_readiness"] = {
                    k: gen4[k] for k in ("status", "manifest_sha256", "total_pages", "decl_pages", "pending_corrections")
                    if k in gen4
                }
        if isinstance(sh_comp, dict) and sh_comp.get("present"):
            beh = int(sh_comp.get("behavioral_matched", sh_comp.get("matched", 0)))
            struct = int(sh_comp.get("structural_matched", 0))
            neg = int(sh_comp.get("matched_negative", 0))
            stale = int(sh_comp.get("stale_entries", 0)) + int(sh_comp.get("unavailable_evidence", 0))
            sh_summary["comparison_behavioral"] = beh
            sh_summary["comparison_structural"] = struct
            sh_summary["comparison_negative"] = neg
            sh_summary["comparison_matched"] = beh + neg
            sh_summary["comparison_discrepancies"] = int(sh_comp.get("discrepancies", 0))
            sh_summary["comparison_stale"] = stale
            sh_summary["comparison_total"] = int(sh_comp.get("total_comparisons", 0))
        if cap_compact is not None:
            sh_summary["capacity_pressure"] = cap_compact
        capsule["self_hosted"] = sh_summary
    if isinstance(prov.get("artifact_id"), str):
        capsule["provenance"]["artifact_id"] = prov["artifact_id"]
    if doc.get("invalidated_reasons"):
        capsule["invalidated_reasons"] = list(doc.get("invalidated_reasons") or [])[:6]
    if diag is not None:
        ssa_op = diag.get("ssa_operation") if isinstance(diag.get("ssa_operation"), dict) else {}
        types = diag.get("types") if isinstance(diag.get("types"), dict) else {}
        decls = diag.get("authoritative_declarations") if isinstance(diag.get("authoritative_declarations"), dict) else {}
        src_loc = None
        err_callable = diag.get("error_callable")
        obs_nom = types.get("observed_nominal_identity")
        for candidate_id in (err_callable, obs_nom):
            if isinstance(candidate_id, str) and candidate_id in decls:
                d_entry = decls[candidate_id]
                if isinstance(d_entry, dict) and d_entry.get("file"):
                    line = ssa_op.get("source_line") if candidate_id == err_callable and ssa_op.get("source_line") else d_entry.get("line")
                    src_loc = f"{d_entry['file']}:{line}" if line else str(d_entry["file"])
                    break
        code = diag.get("error_code", 0)
        capsule["diagnosis"] = {
            "ok": bool(diag.get("ok")),
            "error_code": code if type(code) is int else None,
            "error_label": diag.get("error_label"),
            "callable": err_callable,
            "ssa_op": ssa_op.get("kind"),
            "observed_type": types.get("observed"),
            "observed_nominal": obs_nom,
            "source": src_loc,
        }
        request = diag.get("request_failure")
        if isinstance(request, dict):
            capsule["diagnosis"]["request_failure"] = {
                key: request[key] for key in ("phase", "rejecting_component", "classification",
                                             "supplied_capacity", "required_capacity")
                if key in request
            }
        selected = prov.get("declaration_identity")
        declaration = decls.get(selected) if isinstance(selected, str) else None
        if isinstance(declaration, dict):
            capsule["declaration"] = {
                key: declaration[key] for key in ("identity", "file", "byte_span", "provider")
                if key in declaration
            }
    doc_findings = (providers.get("doctor") or {}).get("findings") if isinstance(providers.get("doctor"), dict) else []
    capsule["providers"] = {
        "language_service": (providers.get("language_service") or {}).get("status") if isinstance(providers.get("language_service"), dict) else "unknown",
        "doctor": (providers.get("doctor") or {}).get("status") if isinstance(providers.get("doctor"), dict) else "unknown",
        "debug": (providers.get("debug") or {}).get("status") if isinstance(providers.get("debug"), dict) else "unknown",
        "doctor_findings_count": len(doc_findings) if isinstance(doc_findings, list) else 0,
    }
    capsule["measurements"] = {
        "provider_launches": 0 if reused else int(meas.get("provider_launches", 0)),
        "heavyweight_compile_launched": False,
    }
    return capsule


def _observe_compiler_investigation(session) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Query bound read-only compiler diagnosis projection (0 compiles)."""
    binding = verification_module.session_binding(session, COMPILER_DIAGNOSIS_CAPABILITY)
    if binding is None:
        return None, None
    avail = str((binding.get("availability") or {}).get("status", "unknown"))
    siblings = _sibling_provider_statuses(session)
    if avail != "available":
        partial = {
            "schema_version": COMPILER_DIAGNOSIS_SCHEMA,
            "status": "provider_unavailable",
            "freshness": "unavailable",
            "reused": False,
            "delivery_completeness": "partial",
            "unavailable_providers": [COMPILER_DIAGNOSIS_CAPABILITY],
            "reason": f"binding availability is {avail}",
            "compiler_provenance": {"compiler_repository": "mncs-compiler"},
            "bootstrap_status": {"stage1_to_stage2_rebuild": "UNKNOWN", "stage1_claimed": False, "stage2_claimed": False},
            "measurements": {"provider_launches": 0, "heavyweight_compile_launched": False},
        }
        return partial, _compact_compiler_investigation(partial, reused=False)

    argv: list[str] = []
    checkout = _compiler_checkout(session)
    if checkout is not None:
        argv = ["--checkout", str(checkout)]
    try:
        res = session.invoke(
            COMPILER_DIAGNOSIS_CAPABILITY, argv,
            timeout_seconds=15, output_limit_bytes=65536,
        )
    except Exception as exc:
        partial = {
            "schema_version": COMPILER_DIAGNOSIS_SCHEMA,
            "status": "provider_unavailable",
            "freshness": "unavailable",
            "reused": False,
            "delivery_completeness": "partial",
            "unavailable_providers": [COMPILER_DIAGNOSIS_CAPABILITY],
            "reason": f"provider invocation failed: {exc}"[:200],
            "compiler_provenance": {"compiler_repository": "mncs-compiler"},
            "bootstrap_status": {"stage1_to_stage2_rebuild": "UNKNOWN", "stage1_claimed": False, "stage2_claimed": False},
            "measurements": {"provider_launches": 1, "heavyweight_compile_launched": False},
        }
        return partial, _compact_compiler_investigation(partial, reused=False)

    if not isinstance(res, dict) or res.get("status") != "ok":
        detail = str((res or {}).get("stderr") or (res or {}).get("status") or "error")[:200]
        partial = {
            "schema_version": COMPILER_DIAGNOSIS_SCHEMA,
            "status": "provider_unavailable",
            "freshness": "unavailable",
            "reused": False,
            "delivery_completeness": "partial",
            "unavailable_providers": [COMPILER_DIAGNOSIS_CAPABILITY],
            "reason": f"provider returned {detail}",
            "compiler_provenance": {"compiler_repository": "mncs-compiler"},
            "bootstrap_status": {"stage1_to_stage2_rebuild": "UNKNOWN", "stage1_claimed": False, "stage2_claimed": False},
            "measurements": {"provider_launches": 1, "heavyweight_compile_launched": False},
        }
        return partial, _compact_compiler_investigation(partial, reused=False)

    try:
        doc = json.loads(res.get("stdout") or "")
    except ValueError as exc:
        partial = {
            "schema_version": COMPILER_DIAGNOSIS_SCHEMA,
            "status": "provider_unavailable",
            "freshness": "unavailable",
            "reused": False,
            "delivery_completeness": "partial",
            "unavailable_providers": [COMPILER_DIAGNOSIS_CAPABILITY],
            "reason": f"invalid provider JSON: {exc}"[:200],
            "compiler_provenance": {"compiler_repository": "mncs-compiler"},
            "bootstrap_status": {"stage1_to_stage2_rebuild": "UNKNOWN", "stage1_claimed": False, "stage2_claimed": False},
            "measurements": {"provider_launches": 1, "heavyweight_compile_launched": False},
        }
        return partial, _compact_compiler_investigation(partial, reused=False)

    if not isinstance(doc, dict) or doc.get("schema_version") != COMPILER_DIAGNOSIS_SCHEMA:
        return None, None

    # Reflect any sibling providers missing/unavailable in the session scope
    unavail = list(doc.get("unavailable_providers") or [])
    for repo_name, status in siblings.items():
        if status != "available" and repo_name not in unavail:
            unavail.append(repo_name)
    doc["unavailable_providers"] = sorted(set(unavail))
    if doc["unavailable_providers"]:
        doc["delivery_completeness"] = "partial"
    meas = dict(doc.get("measurements") or {})
    meas["provider_launches"] = int(meas.get("provider_launches", 0)) + 1
    meas["heavyweight_compile_launched"] = False
    doc["measurements"] = meas
    return doc, _compact_compiler_investigation(doc, reused=False)


def _epoch_inputs(session, failures: list[dict[str, Any]],
                  depth: str) -> dict[str, Any]:
    bindings: dict[str, str] = {}
    for capability in (COHERENCE_CAPABILITY, DEBUG_CAPABILITY):
        binding = verification_module.session_binding(session, capability)
        if binding is None:
            bindings[capability] = "unbound"
        else:
            bindings[capability] = str(binding.get("availability", {}).get("status"))
    inputs: dict[str, Any] = {
        "failures": {str(item["failure_key"]): digest_hex(
            {"class": item["failure_class"], "subject": item["subject_sha"],
             "request": item["request_digest"],
             "toolchain": item["toolchain_identity"],
             "source": item["has_source"], "request_present": item["has_request"]})
            for item in failures},
        "bindings": bindings,
        "toolchain": verification_module.toolchain_identity(session),
        "lifecycle": session.snapshot.get("lifecycle", "active"),
        "depth": depth,
    }
    comp_epoch = _compiler_investigation_epoch(session)
    if comp_epoch is not None:
        inputs["compiler_investigation"] = comp_epoch
    return inputs


def ambient_pass(session, *, mode: str = "ambient",
                 max_captures: int = DEFAULT_MAX_CAPTURES,
                 depth: str = "minimal",
                 only: str | None = None) -> dict[str, Any]:
    """Explain recorded verification FAILs; capture only stale ones."""
    started = utcnow()
    clock_started = time.monotonic()
    if depth not in DEPTHS:
        depth = "minimal"
    rows = _state_rows(session)
    verification_rows = _verification_rows(session)
    workspace_root = _workspace_root(session)
    if workspace_root is None:
        return _finish(session, started, clock_started, [], rows, 0, mode,
                       depth, {"reason": "workspace-unavailable"},
                       "no-workspace", None)
    obligations = _obligation_index(workspace_root)
    failures, observed = observe_failures(session, verification_rows, depth,
                                          obligations)
    if only is not None:
        failures = [item for item in failures
                    if str(item["failure_key"]) == only]
        if not failures:
            return _finish(session, started, clock_started, [], rows,
                           observed, mode, depth,
                           {"reason": f"unknown-failure:{only}"},
                           f"unknown:{only}", None)
    epoch_inputs = _epoch_inputs(session, failures, depth)
    epoch = digest_hex(epoch_inputs)
    stored = session.snapshot.get("diagnostic_epoch") or {}
    if (stored.get("epoch") == epoch and mode == "ambient"
            and evidence_store.cacheable(
                session, "diagnostics", stored.get("evidence_ref"))):
        summary = dict(stored.get("summary") or {})
        summary["epoch_reused"] = True
        summary["elapsed_seconds"] = round(time.monotonic() - clock_started, 3)
        out_res: dict[str, Any] = {"summary": summary, "reused": True,
                                   "evidence": stored.get("evidence_ref")}
        cached_comp = stored.get("compiler_investigation")
        if isinstance(cached_comp, dict):
            reused_comp = dict(cached_comp)
            reused_comp["reused"] = True
            reused_comp["measurements"] = {
                "provider_launches": 0,
                "heavyweight_compile_launched": False,
            }
            out_res["compiler_investigation"] = reused_comp
        return out_res
    comp_full, comp_capsule = _observe_compiler_investigation(session)
    if not failures:
        # Reactive fast path: nothing fails, so there is nothing to
        # decide. The empty epoch still caches, so healthy re-entry
        # costs one digest, not one native invocation.
        empty = {"summary": {"failures": 0, "current": 0, "queued": 0,
                             "deferred": 0, "unsupported": 0, "escalated": 0},
                 "diagnostics": [], "capture_queue": []}
        return _finish(session, started, clock_started, [], {}, observed,
                       mode, depth, None, epoch, empty,
                       compiler_investigation_full=comp_full,
                       compiler_investigation_capsule=comp_capsule)
    if not verification_module.binding_available(session, COHERENCE_CAPABILITY):
        return _finish(session, started, clock_started, [], rows, observed,
                       mode, depth, {"reason": "coherence-unavailable"},
                       f"uncached:{mode}:{epoch}", None,
                       compiler_investigation_full=comp_full,
                       compiler_investigation_capsule=comp_capsule)
    provider_available = verification_module.binding_available(
        session, DEBUG_CAPABILITY)
    request = _coherence_request(session, failures, rows, max_captures,
                                 provider_available)
    coherence = request_coherence(session, request)
    if coherence is None:
        return _finish(session, started, clock_started, [], rows, observed,
                       mode, depth, {"reason": "coherence-failed"},
                       f"uncached:{mode}:{epoch}", None,
                       compiler_investigation_full=comp_full,
                       compiler_investigation_capsule=comp_capsule)
    by_key = {str(item["failure_key"]): item for item in failures}
    verdicts = {item["failure_key"]: item
                for item in coherence.get("diagnostics", [])
                if isinstance(item, dict)
                and isinstance(item.get("failure_key"), str)}
    queue = [key for key in coherence.get("capture_queue", [])
             if isinstance(key, str) and key in by_key]
    results: list[dict[str, Any]] = []
    next_rows: dict[str, dict[str, Any]] = {}
    failure: dict | None = None
    observation_incomplete = False
    for key, item in by_key.items():
        verdict = verdicts.get(key) or {}
        context = item.get("context") or {}
        record: dict[str, Any] = {
            "failure": key,
            "obligation": context.get("obligation", ""),
            "repository": context.get("repository", ""),
            "test_id": context.get("test_id", ""),
            "failure_class": item["failure_class"],
            "status": verdict.get("status", "unknown"),
            "reason": verdict.get("reason", "unknown"),
            "operation": verdict.get("operation", "none"),
            "deferred": bool(verdict.get("deferred", False)),
        }
        if key in queue and verdict.get("status") in (
                "capture_required", "extend_required"):
            obligation = obligations.get(str(context.get("obligation", "")))
            if obligation is None or context.get("result_missing"):
                record["outcome"] = "not-captured"
                record["detail"] = "subject-unresolvable"
            else:
                # The monotonic nonce keeps tags unique even when two
                # passes start within the same second; each witness
                # keeps its own directory.
                capture_tag = (f"{digest_hex({'key': key})[:8]}-"
                               f"{digest_hex({'at': started, 'nonce': time.monotonic_ns()})[:8]}")
                witness, problem = capture_witness(
                    session, item, obligation, depth, capture_tag)
                record["captured"] = witness is not None
                record["capture_tag"] = capture_tag
                if witness is None:
                    if (isinstance(problem, dict)
                            and problem.get("kind") == "coordination-deferred"):
                        record["outcome"] = "deferred"
                        record["capture_disposition"] = "coordination-deferred"
                        record["detail"] = problem.get(
                            "reason", "coordination deferred",
                        )
                        record["coordination"] = {
                            field: problem[field]
                            for field in (
                                "required_coordination", "coordination_status",
                                "next_step", "authority_event_reference",
                            )
                            if field in problem
                        }
                        observation_incomplete = True
                        authority_reference = problem.get(
                            "authority_event_reference",
                        )
                        causes = (
                            [authority_reference["identity"]]
                            if isinstance(authority_reference, dict)
                            and isinstance(authority_reference.get("identity"), str)
                            else None
                        )
                        session._emit(
                            "diagnostic.deferred", "environment",
                            {
                                "failure": key,
                                "reason": "coordination-required",
                                "coordination": record["coordination"],
                            },
                            causes=causes,
                        )
                    else:
                        record["outcome"] = "unknown"
                        record["detail"] = problem
                        failure = {"reason": f"capture-failed:{key}",
                                   "detail": problem}
                        session._emit("diagnostic.failed", "environment",
                                      {"failure": key, "detail": problem})
                else:
                    evidence_id = f"dw-{digest_hex({'key': key, 'at': started})[:12]}"
                    evidence = {
                        "failure_key": key,
                        "subject_sha": item["subject_sha"],
                        "request_digest": item["request_digest"],
                        "toolchain_identity": item["toolchain_identity"],
                        "depth": depth,
                        "witness_ref": str(witness.get("witness_id", "")),
                        "capture_complete": True,
                    }
                    next_rows[key] = {
                        "evidence": evidence,
                        "evidence_id": evidence_id,
                        "depth": depth,
                        "witness_class": str((witness.get("outcome") or {}).get(
                            "failure_class", "")),
                        "source": str(context.get("source", "")),
                        "source_span": dict(context.get("source_span") or {}),
                        "capture_tag": capture_tag,
                        "captured_at": utcnow(),
                    }
                    record["outcome"] = "captured"
                    record["evidence_id"] = evidence_id
                    record["witness_ref"] = evidence["witness_ref"]
                    record["witness_class"] = next_rows[key]["witness_class"]
                    record["source"] = next_rows[key]["source"]
                    record["source_span"] = next_rows[key]["source_span"]
                    session._emit("diagnostic.captured", "environment",
                                  {"failure": key, "evidence_id": evidence_id,
                                   "depth": depth,
                                   "witness": evidence["witness_ref"]})
        elif verdict.get("status") in ("capture_required", "extend_required"):
            record["outcome"] = "deferred"
            session._emit("diagnostic.deferred", "environment",
                          {"failure": key, "reason": "budget_deferred"})
        elif verdict.get("status") == "current":
            record["outcome"] = "current"
            record["evidence_id"] = (rows.get(key) or {}).get("evidence_id", "")
            record["witness_ref"] = verdict.get("witness_ref", "")
            kept = rows.get(key)
            if isinstance(kept, dict):
                next_rows[key] = kept
        elif verdict.get("status") == "unsupported":
            record["outcome"] = "unsupported"
        elif verdict.get("status") == "escalate":
            record["outcome"] = "escalated"
            session._emit("diagnostic.deferred", "environment",
                          {"failure": key,
                           "reason": verdict.get("reason", "escalate")})
        else:
            record["outcome"] = "unknown"
        results.append(record)
    if failure is None:
        if only is not None or observation_incomplete:
            # A filtered explicit pass merges; only a full observation may
            # prune keys that no longer fail. Coordination deferral also
            # makes the pass incomplete, so preserve prior evidence.
            merged = dict(rows)
            merged.update(next_rows)
            rows = merged
        else:
            rows = next_rows
    return _finish(session, started, clock_started, results, rows,
                   observed, mode, depth, failure, epoch, coherence,
                   observation_complete=not observation_incomplete,
                   compiler_investigation_full=comp_full,
                   compiler_investigation_capsule=comp_capsule)


def _finish(session, started: str, clock_started: float,
            results: list[dict], rows: dict, observed: int,
            mode: str, depth: str, failure: dict | None,
            epoch: str, coherence: dict | None, *,
            observation_complete: bool = True,
            compiler_investigation_full: dict[str, Any] | None = None,
            compiler_investigation_capsule: dict[str, Any] | None = None) -> dict[str, Any]:
    native = (coherence or {}).get("summary") or {}
    summary = {"failures": len(results),
               "observed": observed,
               "current": 0, "captured": 0, "deferred": 0,
               "coordination_deferred": 0,
               "unsupported": int(native.get("unsupported", 0)),
               "escalated": int(native.get("escalated", 0)),
               "blockers": 0, "depth": depth,
               "epoch_reused": False}
    capsule: list[str] = []
    for record in results:
        outcome = record.get("outcome")
        if outcome == "current":
            summary["current"] += 1
        if record.get("captured"):
            summary["captured"] += 1
        if outcome == "deferred":
            summary["deferred"] += 1
        if record.get("capture_disposition") == "coordination-deferred":
            summary["coordination_deferred"] += 1
        if outcome in ("escalated", "captured"):
            capsule.append(str(record.get("failure")))
    summary["capsule_ids"] = capsule[:MAX_CAPSULE_IDS]
    summary["blockers"] = summary["escalated"] + (
        1 if failure is not None else 0)
    snapshot = session.snapshot
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    campaign = snapshot.get("campaign")
    campaign = campaign if isinstance(campaign, dict) else {}
    intent = snapshot.get("intent")
    intent = intent if isinstance(intent, dict) else {}
    provenance = snapshot.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}

    def context_value(value: Any, limit: int = 512) -> str | None:
        return value if (isinstance(value, str) and value.strip()
                         and len(value) <= limit) else None

    related_work = {"session_id": session.session_id}
    for key, value in (
        ("campaign_id", campaign.get("identity")),
        ("work_intent_id", intent.get("identity")),
        ("work_intent_goal", intent.get("goal")),
        ("environment_id", snapshot.get("environment_id")),
    ):
        selected = context_value(value, 512 if key == "work_intent_goal" else 160)
        if selected is not None:
            related_work[key] = selected
    recording_context = {"session_id": session.session_id}
    for key, value in (
        ("campaign_id", campaign.get("identity")),
        ("consumer_id", snapshot.get("consumer_id")),
        ("work_intent_id", intent.get("identity")),
        ("environment_id", snapshot.get("environment_id")),
        ("definition_id", provenance.get("definition_id")),
        ("environment_version", snapshot.get("environment_version")),
    ):
        selected = context_value(value, 160)
        if selected is not None:
            recording_context[key] = selected
    evidence = {"schema_version": SCHEMA, "mode": mode, "depth": depth,
                "started_at": started, "finished_at": utcnow(),
                "related_work": related_work,
                "recording_context": dict(recording_context),
                "summary": summary, "results": results,
                "failure": failure,
                "coherence_summary": dict(native)}
    if compiler_investigation_full is not None:
        evidence["compiler_investigation"] = compiler_investigation_full
    evidence_ref = _write_evidence(session, evidence, mode)
    summary["elapsed_seconds"] = round(time.monotonic() - clock_started, 3)
    if failure is None:
        session.snapshot["diagnostic_state"] = rows
    history = list(session.snapshot.get("diagnostic_history") or [])
    history.append({"at": utcnow(), "mode": mode, "depth": depth,
                    "summary": dict(summary), "evidence_ref": evidence_ref,
                    "recording_context": dict(recording_context)})
    session.snapshot["diagnostic_history"] = history[-MAX_HISTORY:]
    # Transport/capture failures never cache their epoch: the next pass
    # must re-observe, not replay a degraded world. Recorded witnesses
    # cache normally because bound evidence is exact.
    if mode == "ambient" and failure is None and observation_complete:
        stored_epoch = epoch
    else:
        stored_epoch = f"uncached:{mode}:{epoch}"
    epoch_record: dict[str, Any] = {
        "epoch": stored_epoch,
        "summary": dict(summary), "evidence_ref": evidence_ref,
        "at": utcnow()}
    if compiler_investigation_capsule is not None:
        epoch_record["compiler_investigation"] = compiler_investigation_capsule
    session.snapshot["diagnostic_epoch"] = epoch_record
    _append_session_evidence(session, summary, results, mode, depth)
    try:
        session._save()
    except (OSError, ValueError):
        summary["persisted"] = False
    else:
        summary["persisted"] = True
    out_val: dict[str, Any] = {"summary": summary, "reused": False,
                               "evidence": evidence_ref}
    if compiler_investigation_capsule is not None:
        out_val["compiler_investigation"] = compiler_investigation_capsule
    return out_val


def _write_evidence(session, evidence: dict[str, Any],
                    mode: str) -> str:
    stored = evidence_store.publish(session, "diagnostics", evidence)
    if stored is not None:
        return stored
    directory = _artifact_directory(session, "evidence")
    ref = f"diagnostic-{mode}-{digest_hex(evidence['finished_at'])[:12]}.json"
    path = directory / ref
    try:
        path.write_text(json.dumps(evidence, indent=2, sort_keys=True),
                        encoding="utf-8")
    except OSError:
        return "diagnostic-evidence-unwritable"
    return f"sessions/{session.session_id}/diagnostic-artifacts/evidence/{ref}"


def _append_session_evidence(session, summary: dict[str, Any],
                             results: list[dict], mode: str,
                             depth: str) -> None:
    entry = {
        "schema_version": EVIDENCE_SCHEMA,
        "session": session.session_id,
        "consumer": session.snapshot.get("consumer_id"),
        "mode": mode,
        "depth": depth,
        "summary": {key: summary.get(key) for key in
                    ("failures", "current", "captured", "deferred",
                     "coordination_deferred", "unsupported", "escalated",
                     "blockers")},
        "diagnostics": [
            {"failure": record.get("failure"),
             "obligation": record.get("obligation"),
             "repository": record.get("repository"),
             "outcome": record.get("outcome"),
             "status": record.get("status"),
             "reason": record.get("reason"),
             "operation": record.get("operation"),
             "capture_disposition": record.get("capture_disposition"),
             "coordination": record.get("coordination"),
             "evidence_id": record.get("evidence_id"),
             "witness_ref": record.get("witness_ref"),
             "witness_class": record.get("witness_class"),
             "source": record.get("source")}
            for record in results],
        "recorded_at": utcnow(),
    }
    try:
        directory = _artifact_directory(session)
        path = directory / "session-evidence.jsonl"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError:
        pass


def terse(session) -> dict[str, Any]:
    """Compact diagnostic status for normal agent context."""
    stored = session.snapshot.get("diagnostic_epoch") or {}
    summary = dict(stored.get("summary") or {})
    diag_block: dict[str, Any] = {
        "failures": summary.get("failures", 0),
        "current": summary.get("current", 0),
        "captured": summary.get("captured", 0),
        "escalated": summary.get("escalated", 0),
        "blockers": summary.get("blockers", 0),
        "capsule_ids": summary.get("capsule_ids", []),
        "evidence": stored.get("evidence_ref"),
    }
    comp = stored.get("compiler_investigation")
    if isinstance(comp, dict):
        diag_block["compiler_investigation"] = comp
    return {"diagnostic": diag_block}


def read_evidence(session) -> dict[str, Any]:
    """Full diagnostic evidence for explicit inspection."""
    stored = session.snapshot.get("diagnostic_epoch") or {}
    ref = stored.get("evidence_ref", "")
    if evidence_store.is_store_reference(ref):
        return {"evidence": evidence_store.read(session, "diagnostics", ref),
                "history": session.snapshot.get("diagnostic_history") or []}
    if not ref or not ref.startswith("sessions/"):
        return {"evidence": None, "history": session.snapshot.get(
            "diagnostic_history") or []}
    path = (session.store.state_dir / ref).resolve()
    try:
        if not path.is_relative_to(session.store.state_dir.resolve()):
            raise OSError("evidence escapes state root")
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        evidence = None
    return {"evidence": evidence, "history": session.snapshot.get(
        "diagnostic_history") or []}
