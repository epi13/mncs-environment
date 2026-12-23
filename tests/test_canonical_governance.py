"""Explicit canonical governance consultation in Environment intent/authority."""

from __future__ import annotations

import unittest

from mncs_rights_provenance import governance as rights_governance

from mncs_env import authority, governance, intent

REPO = "mncs-atlas"


def _grant(**overrides):
    grant = {
        "grant_id": "grant-write",
        "issuer": "owner",
        "subject": "ses_agent",
        "actions": ["write"],
        "scope": {"kind": "repository", "repository": REPO},
        "basis": "explicit-owner-approval",
        "issued_at": 100,
        "effective_at": 100,
        "expires_at": 4_000_000_000,
        "evidence": [{"kind": "approval", "digest": "sha256:approval"}],
    }
    grant.update(overrides)
    return grant


def _responsibility(**overrides):
    item = {
        "responsibility_id": "resp-write",
        "assigned_by": "owner",
        "subject": "ses_agent",
        "actions": ["write"],
        "scope": {"kind": "repository", "repository": REPO},
        "assigned_at": 100,
        "effective_at": 100,
        "expires_at": 4_000_000_000,
    }
    item.update(overrides)
    return rights_governance.accept_responsibility(
        item,
        actor="ses_agent",
        accepted_at=200,
        evidence=[{"kind": "acceptance", "digest": "sha256:accept"}],
    )


def _provenance(**overrides):
    record = {
        "record_id": "prov-write",
        "actor": "ses_agent",
        "action": "write",
        "resource": {"kind": "repository", "repository": REPO},
        "evidence": [{"kind": "operation", "digest": "sha256:op"}],
        "recorded_at": 300,
    }
    record.update(overrides)
    return rights_governance.seal_provenance_record(record)


def _config(**overrides):
    value = {
        "schema_version": governance.SCHEMA,
        "grants": [_grant()],
        "responsibilities": [_responsibility()],
        "provenance_records": [_provenance()],
        "required_actions": ["write"],
        "require_responsibility": True,
    }
    value.update(overrides)
    return value


def _intent(**overrides):
    raw = {
        "goal": "canonical governance fixture",
        "repositories": [REPO],
        "canonical_governance": _config(),
    }
    raw.update(overrides)
    return intent.parse(raw)


def _context(**intent_overrides):
    return authority.build_context(
        subject="ses_agent",
        intent=_intent(**intent_overrides),
        protected_repos=[],
    )


class CanonicalGovernanceTests(unittest.TestCase):
    def test_valid_config_is_normalized_and_preserved_in_intent(self) -> None:
        parsed = _intent()
        config = parsed["canonical_governance"]
        self.assertEqual(config["schema_version"], governance.SCHEMA)
        self.assertEqual(config["required_actions"], ["write"])
        self.assertEqual(config["grants"][0]["grant_id"], "grant-write")
        self.assertEqual(config["responsibilities"][0]["accepted_by"], "ses_agent")
        rebuilt = intent.parse({**{k: v for k, v in parsed.items() if k not in ("identity", "schema_version")}})
        self.assertEqual(rebuilt["canonical_governance"], config)

    def test_malformed_config_is_rejected(self) -> None:
        bad_cases = [
            {"schema_version": "wrong"},
            {"grants": "not-a-list"},
            {"grants": [_grant(subject=None)]},
            {"responsibilities": [{"responsibility_id": "bad"}]},
            {"provenance_records": [dict(_provenance(), action="tampered")]},
            {"required_actions": ["write", 3]},
            {"require_responsibility": "yes"},
            {"unknown_field": True},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(intent.IntentError):
                    intent.parse({
                        "goal": "bad",
                        "repositories": [REPO],
                        "canonical_governance": bad,
                    })

    def test_config_absent_preserves_authority_behavior(self) -> None:
        parsed = intent.parse({"goal": "legacy", "repositories": [REPO]})
        self.assertNotIn("canonical_governance", parsed)
        context = authority.build_context(
            subject="ses_agent", intent=parsed, protected_repos=[]
        )
        self.assertNotIn("canonical_governance", context)
        verdict = authority.evaluate(
            context, action="verify", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "allow")

    def test_explicit_grant_and_accepted_responsibility_authorize_write(self) -> None:
        context = _context()
        authority_context = dict(context)
        authority_context["writable"] = []
        verdict = authority.evaluate(
            authority_context, action="write", target=REPO, repo_facts={REPO: {"clean": True, "main_branch": True}},
            session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "allow", verdict)
        self.assertEqual(verdict["authorization_basis"], "canonical-governance")
        self.assertTrue(verdict["canonical_governance"]["allowed"])

    def test_grant_cannot_establish_workspace_readiness(self):
        for facts in ({}, {REPO: {"clean": False, "main_branch": True}}):
            decision = authority.evaluate(_context(), action="write", target=REPO,
                                          session_id="ses_agent", repo_facts=facts)
            self.assertEqual(decision["verdict"], "defer")
            self.assertEqual(decision["decision_domain"], "coordination")
            self.assertFalse(decision["persistent_authority_required"])

    def test_unaccepted_responsibility_defers_instead_of_allowing(self) -> None:
        config = _config(
            responsibilities=[{
                "responsibility_id": "resp-proposed",
                "assigned_by": "owner",
                "subject": "ses_agent",
                "actions": ["write"],
                "scope": {"kind": "repository", "repository": REPO},
                "assigned_at": 100,
                "effective_at": 100,
            }]
        )
        context = _context(canonical_governance=config)
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="write", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "defer", verdict)
        self.assertEqual(verdict["decision_domain"], "canonical-governance")
        self.assertEqual(
            verdict["canonical_governance"]["responsibility"]["verdict"], "unknown"
        )

    def test_missing_or_explicitly_denied_grant_never_allows(self) -> None:
        missing = _config(grants=[], responsibilities=[])
        context = _context(canonical_governance=missing)
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="write", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "defer", verdict)

        deny = _config(grants=[_grant(grant_id="deny", effect="deny")])
        context = _context(canonical_governance=deny)
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="write", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "deny", verdict)
        self.assertEqual(verdict["decision_domain"], "canonical-governance")

    def test_responsibility_may_be_explicitly_waived(self) -> None:
        config = _config(responsibilities=[], require_responsibility=False)
        context = _context(canonical_governance=config)
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="write", target=REPO, repo_facts={REPO: {"clean": True, "main_branch": True}},
            session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "allow", verdict)

    def test_unconfigured_action_keeps_writable_scope_policy(self) -> None:
        context = _context()
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="mutate", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "deny", verdict)
        self.assertEqual(verdict["decision_domain"], "writable-scope-policy")

    def test_canonical_grant_covers_repository_relative_path(self) -> None:
        context = _context()
        context["writable"] = []
        verdict = authority.evaluate(
            context,
            action="write",
            target=f"{REPO}/src/app.py",
            repo_facts={REPO: {"clean": True, "main_branch": True}},
            session_id="ses_agent",
        )
        self.assertEqual(verdict["verdict"], "allow", verdict)

    def test_protected_scope_still_denies_with_canonical_grant(self) -> None:
        context = _context()
        context["protected_repositories"] = [REPO]
        context["writable"] = []
        verdict = authority.evaluate(
            context, action="write", target=REPO, session_id="ses_agent"
        )
        self.assertEqual(verdict["verdict"], "deny")
        self.assertEqual(verdict["decision_domain"], "protected-policy")

    def test_transition_decision_returns_receipt_only_on_full_verification(self) -> None:
        config = governance.normalize_config(_config())
        request = {
            "schema_version": rights_governance.TRANSITION_SCHEMA,
            "transition_id": "transition-env-1",
            "actor": "ses_agent",
            "action": "write",
            "resource": {"kind": "repository", "repository": REPO},
            "from_state": "ready",
            "to_state": "mutated",
            "precondition": {"expected": "ready", "actual": "ready"},
            "evidence": [{"kind": "operation", "digest": "sha256:op"}],
            "allowed_transitions": {"ready": ["mutated"]},
        }
        decision = governance.evaluate_transition_action(
            config,
            request,
            now=500,
            allowed_transitions={"ready": ["mutated"]},
            require_responsibility=True,
        )
        self.assertEqual(decision["verdict"], "pass", decision.get("reasons"))
        self.assertIsNotNone(decision["receipt"])
        self.assertEqual(
            rights_governance.verify_receipt_chain([decision["receipt"]])["verdict"],
            "pass",
        )
        unbound = governance.evaluate_transition_action(
            config,
            {**request, "evidence": [{"kind": "operation", "digest": "sha256:other"}]},
            now=500,
            allowed_transitions={"ready": ["mutated"]},
            require_responsibility=True,
        )
        self.assertEqual(unbound["verdict"], "fail")
        self.assertIsNone(unbound["receipt"])


    def test_request_cannot_supply_transition_graph_or_waive_responsibility(self) -> None:
        config = governance.normalize_config(_config(
            responsibilities=[],
            require_responsibility=False,
        ))
        request = {
            "schema_version": rights_governance.TRANSITION_SCHEMA,
            "transition_id": "transition-untrusted-graph",
            "actor": "ses_agent",
            "action": "write",
            "resource": {"kind": "repository", "repository": REPO},
            "from_state": "ready",
            "to_state": "mutated",
            "precondition": {"expected": "ready", "actual": "ready"},
            "evidence": [{"kind": "operation", "digest": "sha256:op"}],
            "allowed_transitions": {"ready": ["mutated"]},
            "require_responsibility": False,
        }
        missing_graph = governance.evaluate_transition_action(
            config, request, now=500
        )
        self.assertEqual(missing_graph["verdict"], "unknown")
        self.assertIsNone(missing_graph["receipt"])

        required = governance.evaluate_transition_action(
            config,
            request,
            now=500,
            allowed_transitions={"ready": ["mutated"]},
            require_responsibility=True,
        )
        self.assertEqual(required["verdict"], "unknown")
        self.assertIsNone(required["receipt"])


if __name__ == "__main__":
    unittest.main()
