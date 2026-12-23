"""Bind authenticated session observations to the external Rights evaluator."""

import hashlib
import json
from pathlib import Path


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


def constrain(verdict, config, participant, intent, repo, facts, target, action, scope):
    # This adapter can only narrow an existing Environment decision.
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
