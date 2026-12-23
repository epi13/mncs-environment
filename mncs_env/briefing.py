"""Compact agent update capsules: what changed that matters to this work.

A capsule answers "what changed since my last acknowledged cursor"
with bounded structured facts, ordered safety-first. Structured facts
are authoritative; the one-line summary is a mechanical projection of
counts, never a judgment (no completion percentages, no inferred
intent).

Cursors are durable per-session event indexes. Reconciler-derived
items are recomputed current relevant state (content-identified, so
consumers can dedup); only the own-log cursor advances on ack, and it
never moves backward or jumps silently past the log end.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any

#: Events scanned per brief (bounded).
MAX_SCAN_EVENTS = 200

#: Items admitted per capsule (bounded).
MAX_BRIEF_ITEMS = 30

#: Reconciler observations considered per brief (bounded).
MAX_RECONCILER_ITEMS = 50


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Priority order follows the mission: safety first, progress last.
PRIORITY = {
    "safety": 1,
    "ownership": 2,
    "blockers": 3,
    "diagnostics": 4,
    "verification": 5,
    "coordination": 6,
    "provider": 7,
    "resource": 8,
    "progress": 9,
}

#: Session-log event types mapped to (category, relevance reason).
EVENT_CLASSES = {
    "authority.denied": ("safety", "an authority denial names this session"),
    "authority.escalated": ("safety", "an escalation needs a decision"),
    "authority.evidence-deferred": ("verification", "current evidence is required"),
    "authority.coordination-deferred": (
        "coordination", "an operation needs a coordination prerequisite",
    ),
    "lease.acquired": ("ownership", "claim ownership changed"),
    "lease.acquisition-rejected": (
        "coordination", "a claim request was rejected before publication",
    ),
    "lease.recovered-and-acquired": ("ownership", "stale claim safely recovered"),
    "lease.released": ("ownership", "claim ownership changed"),
    "lease.transferred": ("ownership", "claim ownership changed"),
    "invocation.completed": ("verification", "a capability invocation finished"),
    "capability.invoked": ("progress", "work was invoked"),
    "environment.rpc.read_observed": (
        "progress", "an Environment read operation was observed",
    ),
    "capability.bound": ("provider", "a capability was bound from a provider"),
    "capability.changed": ("diagnostics", "a bound capability changed"),
    "capability.unbound": ("diagnostics", "a bound capability was removed"),
    "capability.available": ("provider", "a capability changed availability"),
    "capability.unavailable": ("provider", "a capability changed availability"),
    "capability.unknown": ("provider", "a capability has no verified invocation contract"),
    "session.checkpointed": ("progress", "a checkpoint bounds prior work"),
    "handoff.created": ("coordination", "a handoff names a new consumer"),
    "session.resumed": ("progress", "participation resumed"),
    "session.completed": ("progress", "lifecycle reached completed"),
    "session.failed": ("diagnostics", "lifecycle reached failed"),
    "session.created": ("progress", "session created"),
    "adapter.observed": ("coordination", "an external adapter reported"),
    "reconciler.observed": ("coordination", "background reconciliation saw a delta"),
    "reconciler.source-reset": ("diagnostics", "a source reset; history may be incomplete"),
}


def classify_event(event: dict[str, Any]) -> dict[str, Any] | None:
    """Project one session-log event to a capsule item (None when routine)."""
    kind = str(event.get("type", ""))
    mapping = EVENT_CLASSES.get(kind)
    if mapping is None:
        return None
    category, reason = mapping
    payload = event.get("payload", {})
    if not isinstance(payload, dict):
        payload = {}
    status = str(payload.get("status", payload.get("outcome_status", "")))
    if kind == "invocation.completed" and status == "ok":
        category, reason = "progress", "an invocation succeeded"
    subject = next((str(payload[key]) for key in
                    ("capability", "operation", "repository", "claim_id", "action")
                    if payload.get(key) is not None), "")
    item = {
        "id": f"{event.get('session_id')}:{event.get('sequence')}",
        "category": category,
        "priority": PRIORITY[category],
        "kind": kind,
        "subject": subject,
        "summary": str(payload.get("reason", payload.get("summary", kind))),
        "at": str(event.get("observed_at", "")),
        "relevance": reason,
        "ref": {"session_id": event.get("session_id"),
                "sequence": event.get("sequence")},
    }
    if kind == "environment.rpc.read_observed":
        outcome = payload.get("outcome_status")
        if outcome in ("succeeded", "failed"):
            item["summary"] = f"Environment read operation {outcome}"
        _add_read_measurements(item, payload)
    if kind in ("authority.coordination-deferred", "authority.evidence-deferred"):
        # Deferral reasons can contain raw targets. Keep the capsule actionable
        # by exposing only bounded machine-readable coordination guidance.
        for key in (
            "action", "coordination_status", "required_coordination", "next_step",
        ):
            candidate = payload.get(key)
            if (isinstance(candidate, str) and len(candidate) <= 160
                    and re.fullmatch(
                        r"[a-z0-9]+(?:-[a-z0-9]+){0,31}", candidate,
                    )):
                item[key] = candidate
        next_step = item.get("next_step")
        item["summary"] = (
            f"Operation deferred; next step: {next_step}"
            if isinstance(next_step, str)
            else "Operation deferred for coordination"
        )
        if payload.get("persistent_authority_required") is False:
            item["persistent_authority_required"] = False
        if payload.get("operation_executed") is False:
            item["operation_executed"] = False
    if kind in ("authority.denied", "session.failed") or status == "failed":
        item["priority"] = PRIORITY["safety"] if kind == "authority.denied" else PRIORITY["diagnostics"]
        item["category"] = "safety" if kind == "authority.denied" else "diagnostics"
    return item


def _add_read_measurements(item: dict[str, Any], payload: dict[str, Any]) -> None:
    """Keep timing projection at the host measurement boundary."""
    availability = payload.get("measurement_availability")
    measurements = payload.get("measurements")
    if not isinstance(availability, dict):
        return
    elapsed_status = availability.get("control_dispatch_elapsed_ms")
    if elapsed_status in ("measured", "unavailable"):
        item["measurement_availability"] = {
            "control_dispatch_elapsed_ms": elapsed_status,
        }
    elapsed = (measurements.get("control_dispatch_elapsed_ms")
               if isinstance(measurements, dict) else None)
    elapsed_value = None
    if type(elapsed) in (int, float):
        try:
            elapsed_value = float(elapsed)
        except OverflowError:
            pass
    if (elapsed_status == "measured"
            and elapsed_value is not None
            and math.isfinite(elapsed_value) and elapsed_value >= 0):
        item["measurements"] = {
            "control_dispatch_elapsed_ms": round(elapsed_value, 3),
        }
        item["measurement_scope"] = (
            "includes Environment session queue wait; not total agent execution duration"
        )


def _relevant_observation(payload: dict[str, Any], session) -> str | None:
    """Explain why a reconciler observation matters to this session (or None)."""
    relations = payload.get("relations", {})
    if not isinstance(relations, dict):
        return None
    intent = session.snapshot.get("intent", {})
    repos = set(intent.get("repositories", []))
    work_ids = set(intent.get("commons_work", []))
    if relations.get("session_id") == session.session_id:
        return "names this session"
    subjects = {str(relations.get(k, "")) for k in
                ("session_id", "claim", "repository", "uri") if relations.get(k)}
    mentioned = {str(r) for r in relations.get("repositories", []) or []}
    if repos and (repos & mentioned or repos & subjects):
        return "touches a repository in this intent"
    if work_ids and str(relations.get("commons_work", "")) in work_ids:
        return "links work this session references"
    if payload.get("kind") == "claim.changed":
        return "claim state changed somewhere in the family"
    severity = str(payload.get("severity", ""))
    if severity in ("warning", "critical"):
        return "elevated severity is family-visible"
    return None


def _progress(session, live_claims: list[dict[str, Any]],
              commons_work: dict[str, Any]) -> dict[str, Any]:
    snapshot = session.snapshot
    artifacts = snapshot.get("artifacts", [])
    invocations = [a for a in artifacts if a.get("kind") == "invocation-result"]
    ok = sum(1 for a in invocations if a.get("status") == "ok")
    failed = sum(1 for a in invocations if a.get("status") not in ("ok", None))
    escalations = [e for e in session._log()
                   if e.get("type") == "authority.escalated"][-5:]
    return {
        "lifecycle": snapshot.get("lifecycle"),
        "consumer_id": snapshot.get("consumer_id"),
        "checkpoints": len(snapshot.get("checkpoints", [])),
        "handoffs": len(snapshot.get("handoffs", [])),
        "artifacts": len(artifacts),
        "invocations": {"ok": ok, "failed": failed},
        "claims_held": [
            {"claim_id": c.get("claim_id"), "repository": c.get("repository"),
             "scope_kind": (c.get("scope") or {}).get("kind")}
            for c in live_claims
            if c.get("session_id") == session.session_id],
        "pending_escalations": [
            {"action": (e.get("payload") or {}).get("action"),
             "target": (e.get("payload") or {}).get("target")}
            for e in escalations],
        "linked_commons_work": commons_work,
        "completion": snapshot.get("completion"),
    }


def build_capsule(session, store, *,
                  commons_work: dict[str, Any] | None = None,
                  reconciler_log: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Assemble the current capsule (does not advance any cursor)."""
    log = session._log()
    total = len(log)
    cursor = session.snapshot.get("brief_cursor", {})
    index = int(cursor.get("index", 0)) if isinstance(cursor, dict) else 0
    index = max(0, min(index, total))
    own_items: list[dict[str, Any]] = []
    candidate_events = []
    for event in log[max(0, total - MAX_SCAN_EVENTS):]:
        sequence = event.get("sequence")
        if not isinstance(sequence, int) or sequence <= index:
            continue
        candidate_events.append(event)
    candidate_observations = []
    for event in (reconciler_log or [])[-MAX_RECONCILER_ITEMS:]:
        if isinstance(event.get("payload", {}), dict):
            candidate_observations.append(event)
    from .native_briefing import project_capsule_inputs_native

    native_projection = project_capsule_inputs_native(
        candidate_events, candidate_observations, session,
    )
    if native_projection is None:
        for event in candidate_events:
            item = classify_event(event)
            if item is not None:
                own_items.append(item)
        observation_relevance = [
            _relevant_observation(event.get("payload", {}), session)
            for event in candidate_observations
        ]
    else:
        native_items, observation_relevance = native_projection
        own_items.extend(item for item in native_items if item is not None)
    cross_items: list[dict[str, Any]] = []
    for event, reason in zip(candidate_observations, observation_relevance, strict=True):
        payload = event.get("payload", {})
        if reason is None:
            continue
        observation = str(payload.get("observation", ""))
        cross_items.append({
            "id": f"reconciler:{observation or event.get('sequence')}",
            "category": "coordination",
            "priority": PRIORITY["coordination"],
            "kind": str(payload.get("kind", "reconciler.observed")),
            "subject": str(payload.get("subject", "")),
            "summary": str(payload.get("summary", "")),
            "at": str(event.get("observed_at", "")),
            "relevance": reason,
            "ref": {"session_id": event.get("session_id"),
                    "sequence": event.get("sequence"),
                    "observation": observation},
        })
    live_claims = [c for c in store.read_claims()
                   if c.get("status") == "held"] if store is not None else []
    progress = _progress(session, live_claims, commons_work or {})
    items = sorted(own_items + cross_items,
                   key=lambda i: (i["priority"], i["at"]))[:MAX_BRIEF_ITEMS]
    counts: dict[str, int] = {}
    for item in items:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    summary = (
        f"session {session.session_id} is {progress['lifecycle']}; "
        f"{total - index} new events since cursor {index}, "
        f"{len(items)} relevant items "
        f"({', '.join(f'{v} {k}' for k, v in sorted(counts.items())) or 'none'}); "
        f"{progress['invocations']['ok']} invocations ok, "
        f"{progress['invocations']['failed']} failed, "
        f"{len(progress['claims_held'])} claims held, "
        f"{len(progress['pending_escalations'])} recent escalations."
    )
    return {
        "schema_version": "mncs.environment.update-capsule/1",
        "session_id": session.session_id,
        "at": utcnow(),
        "cursor": {"index": index, "total": total},
        "intent_goal": (session.snapshot.get("intent") or {}).get("goal", ""),
        "progress": progress,
        "items": items,
        "truncated": len(own_items + cross_items) > len(items),
        "summary": summary,
    }


def acknowledge(session, index: int, consumer: str) -> dict[str, Any]:
    """Advance the durable brief cursor (never backward, never past the end)."""
    total = len(session._log())
    previous = session.snapshot.get("brief_cursor", {})
    previous_index = int(previous.get("index", 0)) if isinstance(previous, dict) else 0
    if index <= previous_index:
        return {"cursor": {"index": previous_index, "total": total},
                "note": "cursor not moved backward"}
    if index > total:
        session.snapshot["brief_cursor"] = {"index": total, "by": consumer,
                                            "at": utcnow()}
        session._save()
        return {"cursor": {"index": total, "total": total},
                "note": f"cursor clamped to log end (asked {index})"}
    session.snapshot["brief_cursor"] = {"index": index, "by": consumer,
                                        "at": utcnow()}
    session._save()
    return {"cursor": {"index": index, "total": total}, "note": "acknowledged"}
