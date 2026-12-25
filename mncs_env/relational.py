"""Canonical relational authority projection for MNCS Environment (Phase V-B).

Promotes relational evaluation to the primary authority path for session checks:
- Resolves exact target checkout observations (never substituting a different
  checkout's facts for an absolute worktree target).
- Evaluates canonical session/claim/governance authority and, when an external
  Rights & Provenance relational provider (`MNCS_RELATIONS_CONFIG`) is bound,
  evaluates exact-effect relations over freshly verified checkout observations.
- Attaches compact, machine-consumable relational projection metadata
  (`authority_path`, `resource_identity`, `permitted`, `next_action`) suitable
  for both agents and deterministic processes without redundant discovery.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def effect_key(repo, facts, target, scope):
    binding = [repo, facts.get("checkout_identity"), facts.get("path"), target, scope]
    if not repo or not (binding[1] or binding[2]):
        raise ValueError("missing checkout identity")
    return (
        "checkout:"
        + hashlib.sha256(
            json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def _select_target_facts(
    repo: str,
    target: str,
    repo_facts: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return the exact observation facts for `target` (never stale main facts)."""
    from . import authority as authority_module

    if repo_facts:
        target_checkout = authority_module.checkout_facts_for_target(target, repo_facts)
        if target_checkout is not None:
            return dict(target_checkout[1])
        direct = repo_facts.get(repo)
        if isinstance(direct, dict):
            return dict(direct)
        key = repo.strip().casefold()
        for k, v in repo_facts.items():
            if isinstance(k, str) and k.strip().casefold() == key and isinstance(v, dict):
                return dict(v)
    return {}


def constrain(verdict, config, participant, intent, repo, facts, target, action, scope):
    """Apply external verified Rights & Provenance relational evaluation."""
    if verdict["verdict"] != "allow":
        return verdict
    try:
        from mncs_rights_provenance import provider, relations
        from . import workspace

        checkout = Path(facts["path"])
        if not checkout.is_absolute():
            raise ValueError("missing absolute checkout")
        current = workspace.inspect_repo(checkout, _refresh=True)
        if current is None:
            raise ValueError("checkout unavailable")
        record = current.record()
        revision = record.get("content_digest") or record.get("head")
        if (
            revision != (facts.get("content_digest") or facts.get("head"))
            or record.get("branch") != facts.get("branch")
            or record.get("dirty") != facts.get("dirty")
        ):
            raise ValueError("checkout observation changed")
        effect = relations.Effect(
            effect_key(repo, facts, target, scope), revision, action
        )
        request = relations.Request(participant, intent, (effect,))
        result = provider.evaluate(Path(config), request)
    except Exception as error:
        return {
            "verdict": "defer",
            "decision_domain": "relational-evidence",
            "reason": f"Rights observation unavailable ({type(error).__name__})",
            "next_step": "refresh-verified-relational-observations",
            "operation_executed": False,
        }
    evidence = {
        "snapshot": result.snapshot,
        "outcome": result.outcome.value,
        "resource": effect.resource,
        "revision": revision,
        "observed_at": result.observed_at,
        "unresolved": [
            f.dimension for f in result.findings if f.verdict != relations.Verdict.PASS
        ],
    }
    if result.outcome == relations.Response.PROCEED:
        return {**verdict, "relations": evidence}
    conflict = result.outcome == relations.Response.COORDINATE
    return {
        "verdict": "deny" if result.outcome == relations.Response.DECLINE else "defer",
        "decision_domain": "coordination" if conflict else "relational-evidence",
        "reason": "Rights response " + result.outcome.value,
        "next_step": "reconcile-coordination"
        if conflict
        else "inspect-relational-evidence",
        "operation_executed": False,
        "relations": evidence,
    }


def evaluate_authority(
    context: dict[str, Any],
    *,
    action: str,
    target: str,
    session_id: str,
    participant: str | None = None,
    repository: str = "",
    claims: dict[str, Any] | None = None,
    repo_facts: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
    relations_config: str | None = None,
) -> dict[str, Any]:
    """Single canonical relational authority path for MNCS Environment.

    Evaluates Environment session/scope/claim/governance authority and, when
    `relations_config` (or `MNCS_RELATIONS_CONFIG`) is set for effectful
    actions, evaluates exact-effect Rights & Provenance relations against the
    exact target checkout observation.
    """
    from . import authority as authority_module

    verdict = authority_module.evaluate(
        context,
        action=action,
        target=target,
        session_id=session_id,
        claims=claims,
        repo_facts=repo_facts,
        scope=scope,
    )
    resolved_repo = repository or authority_module.repository_for_target(target, repo_facts) or ""
    target_facts = _select_target_facts(resolved_repo, target, repo_facts)

    provider_path = (
        relations_config
        if relations_config is not None
        else os.environ.get("MNCS_RELATIONS_CONFIG")
    )
    if (
        provider_path is not None
        and verdict["verdict"] == "allow"
        and action in (*authority_module.MUTATING_ACTIONS, "delete", "merge", "publish", "delegate", "verify")
    ):
        verdict = constrain(
            verdict,
            provider_path,
            participant,
            session_id,
            resolved_repo,
            target_facts,
            target,
            action,
            scope,
        )

    return verdict
