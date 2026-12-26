"""Canonical governance consultation for Environment intent and authority.

Environment keeps its existing writable/scope policy. When an intent supplies
explicit ``canonical_governance`` records, this module delegates the verdict
algebra to :mod:`mncs_rights_provenance.governance`: explicit scoped grants,
explicitly accepted responsibilities, content-addressed provenance, and
verified transitions. Missing facts never become permission. With no such
records every function is a no-op so existing intent behavior is preserved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from . import claims as claims_module


def rights_governance_module():
    """Lazily load mncs_rights_provenance.governance; fail closed when absent."""
    try:
        from mncs_rights_provenance import governance as module
    except ImportError as error:
        raise ValueError(
            "canonical governance requires mncs-rights-provenance, which is unavailable"
        ) from error
    return module

SCHEMA = "mncs.environment.canonical-governance/1"
DEFAULT_REQUIRED_ACTIONS = (
    "write",
    "mutate",
    "execute",
    "delete",
    "merge",
    "publish",
)
_ALLOWED_FIELDS = {
    "schema_version",
    "grants",
    "responsibilities",
    "provenance_records",
    "required_actions",
    "require_responsibility",
}
_MAX_RECORDS = 256


def normalize_config(value: Any) -> dict[str, Any] | None:
    """Validate an explicit canonical-governance block (None stays absent)."""
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("canonical_governance must be an object")
    unknown = set(value) - _ALLOWED_FIELDS
    if unknown:
        raise ValueError(
            "canonical_governance has unsupported fields: " + ", ".join(sorted(unknown))
        )
    schema = value.get("schema_version", SCHEMA)
    if schema != SCHEMA:
        raise ValueError(f"canonical_governance schema_version must be {SCHEMA}")
    rights_governance = rights_governance_module()
    grants = _record_list(value.get("grants", []), "grants", rights_governance.normalize_grant)
    responsibilities = _record_list(
        value.get("responsibilities", []),
        "responsibilities",
        rights_governance.normalize_responsibility,
    )
    raw_provenance = value.get("provenance_records", [])
    if not _bounded_list(raw_provenance, "provenance_records"):
        raise ValueError("canonical_governance provenance_records must be a bounded list")
    provenance: list[dict[str, Any]] = []
    for position, record in enumerate(raw_provenance):
        verified = rights_governance.verify_provenance_record(record)
        if verified.get("verdict") != "pass":
            raise ValueError(
                f"canonical_governance provenance_records[{position}] is invalid: "
                f"{verified.get('reason', 'unverifiable record')}"
            )
        provenance.append(dict(verified["record"]))
    required_raw = value.get("required_actions", list(DEFAULT_REQUIRED_ACTIONS))
    if not isinstance(required_raw, list) or len(required_raw) > 32:
        raise ValueError("canonical_governance required_actions must be a bounded list")
    required_actions: list[str] = []
    for action in required_raw:
        if (not isinstance(action, str) or not action or len(action) > 64
                or "\x00" in action):
            raise ValueError("canonical_governance required_actions entries must be bounded text")
        required_actions.append(action)
    require_responsibility = value.get("require_responsibility", True)
    if not isinstance(require_responsibility, bool):
        raise ValueError("canonical_governance require_responsibility must be boolean")
    return {
        "schema_version": SCHEMA,
        "grants": grants,
        "responsibilities": responsibilities,
        "provenance_records": provenance,
        "required_actions": sorted(set(required_actions)),
        "require_responsibility": require_responsibility,
    }


def _bounded_list(value: Any, field: str) -> bool:
    return isinstance(value, list) and len(value) <= _MAX_RECORDS


def _record_list(value: Any, field: str, normalizer) -> list[dict[str, Any]]:
    if not _bounded_list(value, field):
        raise ValueError(f"canonical_governance {field} must be a bounded list")
    normalized: list[dict[str, Any]] = []
    for position, record in enumerate(value):
        try:
            normalized.append(normalizer(record))
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"canonical_governance {field}[{position}] is invalid: {error}"
            ) from error
    return normalized


def required_for(config: Mapping[str, Any] | None, action: str) -> bool:
    if not isinstance(config, Mapping):
        return False
    required = config.get("required_actions", [])
    return isinstance(required, list) and (action in required or "*" in required)


def environment_scope(repository: str, scope: Mapping[str, Any] | None) -> dict[str, Any]:
    """Map Environment/claim scope vocabulary to the canonical scope record."""
    raw = dict(scope) if isinstance(scope, Mapping) else {"kind": "repository"}
    kind = raw.get("kind", "repository")
    if kind == "paths":
        paths = raw.get("paths") or []
        if not paths:
            return {"kind": "repository", "repository": repository}
        return {
            "kind": "path",
            "repository": repository,
            "paths": [str(item) for item in paths],
        }
    if kind == "repository":
        return {"kind": "repository", "repository": repository}
    if kind == "worktree":
        checkout = raw.get("checkout")
        if isinstance(checkout, str) and checkout:
            return {"kind": "worktree", "repository": repository, "checkout": checkout}
        return {"kind": "repository", "repository": repository}
    if kind == "project":
        identity = raw.get("project_identity") or raw.get("checkout") or raw.get("project")
        if isinstance(identity, str) and identity:
            return {"kind": "project", "repository": repository, "project": identity}
        return {"kind": "repository", "repository": repository}
    return {"kind": "repository", "repository": repository}


def evaluate_authority_action(
    config: Mapping[str, Any] | None,
    *,
    actor: str,
    action: str,
    repository: str,
    scope: Mapping[str, Any] | None,
    now: Any = None,
    evidence_digest: str | None = None,
) -> dict[str, Any]:
    """Evaluate one action against explicit canonical grants/responsibilities.

    Returns ``{"required": False, "verdict": "pass", "allowed": True}`` when
    the action is not governed by this config, preserving prior behavior.
    """
    if not required_for(config, action):
        return {
            "required": False,
            "verdict": "pass",
            "allowed": True,
            "reason": "action is not governed by explicit canonical governance",
        }
    assert isinstance(config, Mapping)
    canonical_scope = environment_scope(repository, scope)
    try:
        rights_governance = rights_governance_module()
    except ValueError as error:
        return {
            "required": True,
            "verdict": "unknown",
            "allowed": False,
            "reason": str(error),
            "scope": canonical_scope,
            "authority": {"verdict": "unknown", "reason": str(error)},
            "responsibility": {"verdict": "unknown", "reason": str(error)},
            "require_responsibility": bool(config.get("require_responsibility", True)),
        }
    authority = rights_governance.evaluate_authority(
        config.get("grants", []),
        actor=actor,
        action=action,
        scope=canonical_scope,
        now=now,
        evidence_digest=evidence_digest,
    )
    require_responsibility = bool(config.get("require_responsibility", True))
    if require_responsibility:
        responsibility = rights_governance.evaluate_responsibility(
            config.get("responsibilities", []),
            actor=actor,
            action=action,
            scope=canonical_scope,
            now=now,
        )
    else:
        responsibility = {
            "verdict": "pass",
            "reason": "responsibility not required by explicit policy",
            "responsibilities": [],
        }
    verdict = rights_governance.transition_verdict(
        authority["verdict"],
        responsibility["verdict"],
        "pass",
        "pass",
        "pass",
        "pass",
        responsibility_required=require_responsibility,
    )
    reasons: list[str] = []
    if authority["verdict"] != "pass":
        reasons.append(f"authority: {authority.get('reason', authority['verdict'])}")
    if responsibility["verdict"] != "pass":
        reasons.append(
            f"responsibility: {responsibility.get('reason', responsibility['verdict'])}"
        )
    return {
        "required": True,
        "verdict": verdict,
        "allowed": verdict == "pass",
        "reason": "canonical governance verified" if verdict == "pass" else "; ".join(reasons),
        "scope": canonical_scope,
        "authority": authority,
        "responsibility": responsibility,
        "require_responsibility": require_responsibility,
    }


def evaluate_transition_action(
    config: Mapping[str, Any] | None,
    request: Mapping[str, Any],
    *,
    now: Any = None,
    evidence_digest: str | None = None,
    allowed_transitions: Mapping[str, Any] | None = None,
    require_responsibility: bool | None = None,
) -> dict[str, Any]:
    """Evaluate a transition using canonical records and a trusted state graph.

    Transition graphs are supplied by the owning lifecycle implementation. A
    request's own transition graph is untrusted input and must never define
    what the evaluator considers legal. Responsibility waivers are likewise
    an explicit caller policy choice, not a requester assertion.
    """
    if config is None:
        return {
            "required": False,
            "verdict": "unknown",
            "allowed": False,
            "reason": "canonical governance is not configured",
            "receipt": None,
        }
    if allowed_transitions is None:
        return {
            "required": True,
            "verdict": "unknown",
            "allowed": False,
            "reason": "trusted transition graph is unavailable",
            "receipt": None,
        }
    responsibility_required = (
        bool(config.get("require_responsibility", True))
        if require_responsibility is None else require_responsibility
    )
    if not isinstance(responsibility_required, bool):
        return {
            "required": True,
            "verdict": "unknown",
            "allowed": False,
            "reason": "responsibility policy is unavailable",
            "receipt": None,
        }
    try:
        rights_governance = rights_governance_module()
    except ValueError as error:
        return {
            "required": True,
            "verdict": "unknown",
            "allowed": False,
            "reason": str(error),
            "receipt": None,
        }
    decision = rights_governance.evaluate_transition(
        request,
        grants=config.get("grants", []),
        responsibilities=config.get("responsibilities", []),
        provenance=config.get("provenance_records", []),
        allowed_transitions=allowed_transitions,
        now=now,
        require_responsibility=responsibility_required,
        evidence_digest=evidence_digest,
    )
    return {"required": True, **decision}


def claims_scope_for(repository: str, scope: Mapping[str, Any] | None) -> dict[str, Any]:
    """Compatibility helper for callers already holding claim-normalized scope."""
    return claims_module.normalize_scope(dict(scope) if scope else None, repository)
