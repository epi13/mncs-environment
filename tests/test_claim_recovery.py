"""Claim recovery: stale/dead claims become recoverable via session liveness.

Doctrine says quiet ownership goes stale and becomes recoverable; these tests
pin liveness-derived recovery in `claims.acquire`. Ordinary acquisition can
recover a safe stale non-exclusive scope, while live, uncertain, and quiet
exclusive owners remain protected.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mncs_env import claims, cli
from mncs_env.session_store import open_store


def _event(sequence: int, observed_at: str) -> dict:
    return {"sequence": sequence, "type": "test.ping",
            "observed_at": observed_at, "payload": {}}


def _snapshot(session_id: str, lifecycle: str) -> dict:
    return {"session_id": session_id, "lifecycle": lifecycle,
            "lifecycle_history": [{"state": lifecycle, "at": claims.utcnow()}]}


class RecoveryFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mncs-claim-recovery-")
        self.addCleanup(self.temp.cleanup)
        self.store = open_store(self.temp.name, "file")

    def seed_session(self, session_id: str, lifecycle: str = "active",
                     last_activity: datetime | None = None,
                     events: bool = True) -> None:
        self.store.save_snapshot(session_id, _snapshot(session_id, lifecycle))
        if events and last_activity is not None:
            self.store.put_event(
                session_id, 1,
                _event(1, last_activity.isoformat(timespec="seconds")))

    def acquire_paths(self, session_id: str, paths, **kwargs):
        kwargs.setdefault("basis", claims.BASIS_EXPLICIT)
        kwargs.setdefault("consumer_id", session_id)
        kwargs.setdefault("reason", "test hold")
        return claims.acquire(
            self.store, repository="r", session_id=session_id,
            scope={"kind": "paths", "paths": list(paths)}, **kwargs)


class OwnerStateTests(RecoveryFixture):
    def test_unknown_session_is_not_known(self):
        owner = claims.owner_state(self.store, "ses_missing")
        self.assertFalse(owner["known"])
        self.assertIsNone(owner["lifecycle"])
        self.assertIsNone(owner["last_activity_at"])

    def test_known_session_reports_lifecycle_and_activity(self):
        moment = datetime.now(timezone.utc) - timedelta(minutes=3)
        self.seed_session("ses_a", "active", moment)
        owner = claims.owner_state(self.store, "ses_a")
        self.assertTrue(owner["known"])
        self.assertEqual(owner["lifecycle"], "active")
        self.assertEqual(claims._parse_time(owner["last_activity_at"]),
                         moment.replace(microsecond=0))

    def test_read_only_observation_does_not_refresh_owner_liveness(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        prior_activity = now - timedelta(hours=3)
        self.seed_session("ses_observed", "active", prior_activity)
        self.store.put_event(
            "ses_observed", 2,
            {
                "sequence": 2,
                "type": "environment.rpc.read_observed",
                "observed_at": now.isoformat(timespec="seconds"),
                "payload": {"operation": "session.inspect"},
            },
        )

        owner = claims.owner_state(self.store, "ses_observed")
        claim = self.acquire_paths("ses_observed", ["evidence/result.json"])
        verdict = claims.classify(claim, owner, now=now)

        self.assertEqual(
            claims._parse_time(owner["last_activity_at"]),
            prior_activity,
        )
        self.assertEqual(len(self.store.read_events("ses_observed")), 2)
        self.assertEqual(verdict["verdict"], "recoverable")
        self.assertEqual(verdict["freshness"], "stale")

    def test_incomplete_event_tail_does_not_infer_quiet_owner(self):
        class TruncatedTailStore:
            def load_snapshot(self, session_id):
                return _snapshot(session_id, "active")

            def read_event_page(self, session_id, *, limit, before_sequence=None):
                self.limit = limit
                self.before_sequence = before_sequence
                return {
                    "events": [{
                        "sequence": index,
                        "type": "environment.rpc.read_observed",
                        "observed_at": claims.utcnow(),
                    } for index in range(limit)],
                    "event_count": limit + 1,
                    "truncated": True,
                }

        now = datetime.now(timezone.utc)
        store = TruncatedTailStore()
        owner = claims.owner_state(store, "ses_truncated_tail")
        record = self.acquire_paths("ses_truncated_tail", ["out/gen.json"])
        verdict = claims.classify(record, owner, now=now + timedelta(hours=3))

        self.assertEqual(store.limit, claims.MAX_OWNER_ACTIVITY_EVENT_TAIL)
        self.assertIsNone(store.before_sequence)
        self.assertEqual(
            owner["error"], "owner-activity-not-established-from-truncated-tail",
        )
        self.assertIsNone(owner["last_activity_at"])
        self.assertEqual(verdict["verdict"], "not-recoverable")

    def test_bounded_projection_does_not_fall_back_to_full_event_history(self):
        class UnindexedStore:
            def load_snapshot(self, session_id):
                return _snapshot(session_id, "active")

            def read_events(self, session_id):
                raise AssertionError("full event history must not be read")

        owner = claims.owner_state(
            UnindexedStore(), "ses_unindexed", require_bounded_events=True,
        )
        self.assertTrue(owner["known"])
        self.assertEqual(
            owner["error"], "bounded-session-event-access-unavailable",
        )
        self.assertIsNone(owner["last_activity_at"])

    def test_terminal_session_is_dead_despite_recent_activity(self):
        moment = datetime.now(timezone.utc) - timedelta(seconds=30)
        self.seed_session("ses_dead", "completed", moment)
        record = self.acquire_paths("ses_dead", ["out/gen.json"])
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_dead"))
        self.assertEqual(verdict["verdict"], "recoverable")
        self.assertIn("completed", verdict["reason"])


class ClassifyTests(RecoveryFixture):
    def test_live_owner_is_live(self):
        moment = datetime.now(timezone.utc) - timedelta(minutes=2)
        self.seed_session("ses_live", "active", moment)
        record = self.acquire_paths("ses_live", ["out/gen.json"])
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_live"))
        self.assertEqual(verdict["verdict"], "live")
        self.assertEqual(verdict["freshness"], "active")

    def test_idle_owner_is_still_live(self):
        moment = datetime.now(timezone.utc) - timedelta(minutes=30)
        self.seed_session("ses_idle", "active", moment)
        record = self.acquire_paths("ses_idle", ["out/gen.json"])
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_idle"))
        self.assertEqual(verdict["verdict"], "live")
        self.assertEqual(verdict["freshness"], "idle")

    def test_quiet_owner_is_recoverable_for_paths_scope(self):
        moment = datetime.now(timezone.utc) - timedelta(hours=3)
        self.seed_session("ses_quiet", "active", moment)
        record = self.acquire_paths("ses_quiet", ["out/gen.json"])
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_quiet"))
        self.assertEqual(verdict["verdict"], "recoverable")
        self.assertEqual(verdict["freshness"], "stale")

    def test_quiet_owner_keeps_exclusive_repository_scope(self):
        moment = datetime.now(timezone.utc) - timedelta(hours=3)
        self.seed_session("ses_quiet", "active", moment)
        record = claims.acquire(self.store, repository="r", session_id="ses_quiet",
                                consumer_id="ses_quiet", basis=claims.BASIS_EXPLICIT,
                                reason="broad lock")
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_quiet"))
        self.assertEqual(verdict["verdict"], "not-recoverable")
        self.assertEqual(verdict["freshness"], "stale")

    def test_legacy_overlong_lease_is_reported_without_changing_expiry(self):
        now = datetime(2026, 1, 2, 12, tzinfo=timezone.utc)
        record = {
            "claim_id": "claim:legacy-overlong",
            "session_id": "ses_quiet",
            "status": "held",
            "acquired_at": "2026-01-01T12:00:00+00:00",
            "expires_at": "2026-01-10T12:00:00+00:00",
            "scope": {"kind": "repository", "exclusive": True},
        }
        original_expiry = record["expires_at"]
        owner = {
            "known": True,
            "lifecycle": "active",
            "last_activity_at": "2026-01-02T09:00:00+00:00",
        }

        verdict = claims.classify(record, owner, now=now)

        self.assertEqual(verdict["verdict"], "not-recoverable")
        self.assertEqual(verdict["freshness"], "stale")
        self.assertEqual(verdict["lease"]["duration_hours"], 216.0)
        self.assertEqual(verdict["lease"]["effective_duration_hours"], 168.0)
        self.assertEqual(verdict["lease"]["effective_expires_at"],
                         "2026-01-08T12:00:00+00:00")
        self.assertEqual(verdict["lease"]["maximum_hours"], claims.MAX_TTL_HOURS)
        self.assertEqual(verdict["lease"]["policy"], "exceeds-current-maximum")
        self.assertIn("claim:legacy-overlong",
                      claims.active_claims([record], now=now))

        bounded_expiry = claims._effective_expiry(record)
        after_bounded_expiry = bounded_expiry + timedelta(seconds=1)
        expired_verdict = claims.classify(record, owner, now=after_bounded_expiry)
        self.assertEqual(expired_verdict["verdict"], "expired")
        self.assertIn("bounded maximum", expired_verdict["reason"])
        self.assertEqual(claims.liveness(record, owner["last_activity_at"],
                                         now=after_bounded_expiry), "expired")
        self.assertEqual(claims.active_claims([record], now=after_bounded_expiry), {})
        self.assertEqual(record["expires_at"], original_expiry)

    def test_failed_owner_frees_even_exclusive_scope(self):
        self.seed_session("ses_failed", "failed",
                          datetime.now(timezone.utc) - timedelta(minutes=1))
        record = claims.acquire(self.store, repository="r", session_id="ses_failed",
                                consumer_id="ses_failed", basis=claims.BASIS_EXPLICIT,
                                reason="broad lock")
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_failed"))
        self.assertEqual(verdict["verdict"], "recoverable")

    def test_unknown_owner_fresh_claim_is_not_recoverable(self):
        record = self.acquire_paths("ses_gone", ["out/gen.json"])
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_gone"))
        self.assertEqual(verdict["verdict"], "not-recoverable")

    def test_unknown_owner_quiet_claim_is_recoverable(self):
        record = self.acquire_paths("ses_gone", ["out/gen.json"])
        future = datetime.now(timezone.utc) + timedelta(hours=3)
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_gone"),
                                  now=future)
        self.assertEqual(verdict["verdict"], "recoverable")

    def test_expired_claim_is_expired(self):
        record = self.acquire_paths("ses_old", ["out/gen.json"])
        future = datetime.now(timezone.utc) + timedelta(hours=25)
        verdict = claims.classify(record, claims.owner_state(self.store, "ses_old"),
                                  now=future)
        self.assertEqual(verdict["verdict"], "expired")


class AcquireRecoveryTests(RecoveryFixture):
    def test_bounded_legacy_lease_stops_blocking_after_maximum(self):
        now = datetime.now(timezone.utc)
        self.seed_session("ses_old", "active", now - timedelta(minutes=2))
        self.seed_session("ses_new", "active", now)
        acquired = now - timedelta(hours=claims.MAX_TTL_HOURS + 1)
        legacy = claims._record(self.store, {
            "schema_version": claims.SCHEMA,
            "claim_id": "claim:r",
            "version": 1,
            "repository": "r",
            "scope": claims.normalize_scope(None, "r"),
            "session_id": "ses_old",
            "consumer_id": "ses_old",
            "basis": claims.BASIS_EXPLICIT,
            "reason": "legacy overlong hold",
            "status": "held",
            "acquired_at": acquired.isoformat(timespec="seconds"),
            "expires_at": (now + timedelta(days=365)).isoformat(
                timespec="seconds"),
            "provenance": {"acquired_by": "ses_old"},
        })
        self.assertEqual(
            claims.explain(legacy, self.store)["verdict"], "expired")

        acquired_claim = claims.acquire(
            self.store, repository="r", session_id="ses_new",
            consumer_id="ses_new", basis=claims.BASIS_EXPLICIT,
            reason="bounded lease elapsed",
        )

        self.assertEqual(acquired_claim["version"], 2)
        history = [row for row in self.store.read_claims()
                   if row.get("claim_id") == legacy["claim_id"]]
        self.assertEqual([row["version"] for row in history], [1, 2])
        self.assertEqual(history[0]["expires_at"], legacy["expires_at"])
        self.assertEqual(
            claims.active_claims(self.store.read_claims())["claim:r"]["session_id"],
            "ses_new",
        )

    def test_live_owner_blocks_recovery_with_explanation(self):
        self.seed_session("ses_live", "active",
                          datetime.now(timezone.utc) - timedelta(minutes=1))
        self.acquire_paths("ses_live", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        with self.assertRaises(claims.ClaimConflict) as raised:
            self.acquire_paths("ses_new", ["out/gen.json"],
                               basis=claims.BASIS_RECOVERY, reason="takeover bid")
        self.assertIn("live", str(raised.exception))
        with self.assertRaises(claims.ClaimConflict):
            self.acquire_paths("ses_new", ["out/gen.json"],
                               basis=claims.BASIS_EXPLICIT, reason="ordinary request")
        holders = claims.holders(self.store.read_claims())["r"]
        self.assertEqual(holders[0]["session_id"], "ses_live")

    def test_dead_owner_releases_scope_before_ttl(self):
        self.seed_session("ses_dead", "failed",
                          datetime.now(timezone.utc) - timedelta(minutes=1))
        victim = self.acquire_paths("ses_dead", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        record = self.acquire_paths("ses_new", ["out/gen.json"],
                                    basis=claims.BASIS_RECOVERY,
                                    reason="dead owner recovery")
        self.assertEqual(record["status"], "held")
        self.assertEqual(record["basis"], claims.BASIS_RECOVERY)
        self.assertEqual(record["provenance"]["recovered_from"][0]["claim_id"],
                         victim["claim_id"])
        self.assertEqual(record["provenance"]["recovered_from"][0]["version"], 1)
        history = [item for item in self.store.read_claims()
                   if item["claim_id"] == victim["claim_id"]]
        # Same scope: v1 victim held, v2 superseded, v3 new holder.
        self.assertEqual([item["status"] for item in
                          sorted(history, key=lambda item: item["version"])],
                         ["held", "superseded", "held"])
        superseded = next(item for item in history if item["status"] == "superseded")
        self.assertEqual(superseded["provenance"]["recovered_by"], "ses_new")
        holders = claims.holders(self.store.read_claims())["r"]
        self.assertEqual(holders[0]["session_id"], "ses_new")

    def test_quiet_owner_paths_scope_recovers(self):
        self.seed_session("ses_quiet", "active",
                          datetime.now(timezone.utc) - timedelta(hours=2))
        self.acquire_paths("ses_quiet", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        record = self.acquire_paths("ses_new", ["out/gen.json"],
                                    basis=claims.BASIS_RECOVERY,
                                    reason="stale recovery")
        self.assertEqual(record["session_id"], "ses_new")

    def test_ordinary_acquisition_recovers_stale_nonexclusive_scope(self):
        self.seed_session("ses_quiet", "active",
                          datetime.now(timezone.utc) - timedelta(hours=2))
        victim = self.acquire_paths("ses_quiet", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        record = self.acquire_paths(
            "ses_new", ["out/gen.json"],
            basis=claims.BASIS_EXPLICIT, reason="ordinary continuation",
        )

        self.assertEqual(record["basis"], claims.BASIS_EXPLICIT)
        self.assertEqual(
            record["provenance"]["recovery_mode"],
            "owner-liveness-classified-and-cas-superseded",
        )
        self.assertEqual(record["provenance"]["recovered_from"], [{
            "claim_id": victim["claim_id"],
            "version": victim["version"],
            "superseded_version": victim["version"] + 1,
            "owner_session": "ses_quiet",
        }])
        history = [
            item for item in self.store.read_claims()
            if item["claim_id"] == victim["claim_id"]
        ]
        self.assertEqual(
            [item["status"] for item in sorted(
                history, key=lambda item: item["version"],
            )],
            ["held", "superseded", "held"],
        )
        self.assertEqual(
            claims.holders(self.store.read_claims())["r"][0]["session_id"],
            "ses_new",
        )

    def test_operation_recovery_supersedes_stale_scope_without_new_owner(self):
        self.seed_session(
            "ses_quiet", "active",
            datetime.now(timezone.utc) - timedelta(hours=2),
        )
        checkout = Path(self.temp.name) / "operation-worktree"
        checkout.mkdir()
        scope = {
            "kind": "worktree", "checkout": str(checkout), "branch": "main",
        }
        victim = claims.acquire(
            self.store, repository="r", session_id="ses_quiet",
            consumer_id="ses_quiet", basis=claims.BASIS_EXPLICIT,
            reason="test hold", scope=scope,
        )
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))

        recovered = claims.recover_stale_conflicts_for_operation(
            self.store,
            repository="r",
            session_id="ses_new",
            consumer_id="ses_new",
            scope=scope,
            reason="recover stale blocker for one serialized provider operation",
            cause_event_reference={
                "identity": "evt_operation_denial",
                "sequence": 1,
                "type": "authority.denied",
            },
        )

        self.assertEqual(len(recovered), 1)
        self.assertEqual(recovered[0]["claim_id"], victim["claim_id"])
        self.assertEqual(recovered[0]["status"], claims.STATUS_SUPERSEDED)
        self.assertEqual(recovered[0]["provenance"]["recovered_by"], "ses_new")
        self.assertEqual(recovered[0]["provenance"]["recovered_from_version"], 1)
        self.assertEqual(
            recovered[0]["provenance"]["operation_cause_event_reference"][
                "identity"
            ],
            "evt_operation_denial",
        )
        self.assertEqual(claims.active_claims(self.store.read_claims()), {})

    def test_operation_recovery_keeps_live_conflict_and_claim_history_unchanged(self):
        self.seed_session(
            "ses_live", "active",
            datetime.now(timezone.utc) - timedelta(minutes=1),
        )
        checkout = Path(self.temp.name) / "operation-worktree"
        checkout.mkdir()
        scope = {
            "kind": "worktree", "checkout": str(checkout), "branch": "main",
        }
        victim = claims.acquire(
            self.store, repository="r", session_id="ses_live",
            consumer_id="ses_live", basis=claims.BASIS_EXPLICIT,
            reason="test hold", scope=scope,
        )
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        records_before = self.store.read_claims()

        with self.assertRaises(claims.ClaimConflict):
            claims.recover_stale_conflicts_for_operation(
                self.store,
                repository="r",
                session_id="ses_new",
                consumer_id="ses_new",
                scope=scope,
                reason="must not recover an active owner",
                cause_event_reference={
                    "identity": "evt_operation_denial",
                    "sequence": 1,
                    "type": "authority.denied",
                },
            )

        self.assertEqual(self.store.read_claims(), records_before)
        self.assertEqual(
            claims.active_claims(self.store.read_claims())[victim["claim_id"]][
                "session_id"
            ],
            "ses_live",
        )

    def test_operation_recovery_keeps_quiet_exclusive_claim_blocking(self):
        self.seed_session(
            "ses_quiet", "active",
            datetime.now(timezone.utc) - timedelta(hours=2),
        )
        victim = claims.acquire(
            self.store,
            repository="r",
            session_id="ses_quiet",
            consumer_id="ses_quiet",
            basis=claims.BASIS_EXPLICIT,
            reason="exclusive repository scope",
        )
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        records_before = self.store.read_claims()

        with self.assertRaises(claims.ClaimConflict):
            claims.recover_stale_conflicts_for_operation(
                self.store,
                repository="r",
                session_id="ses_new",
                consumer_id="ses_new",
                scope={"kind": "worktree", "checkout": "/tmp/worktree"},
                reason="exclusive scope must stay protected",
                cause_event_reference={
                    "identity": "evt_operation_denial",
                    "sequence": 1,
                    "type": "authority.denied",
                },
            )

        self.assertEqual(self.store.read_claims(), records_before)
        self.assertEqual(
            claims.latest_record_for(
                self.store.read_claims(), victim["claim_id"],
            )["status"],
            "held",
        )

    def test_operation_recovery_rejects_broad_scope(self):
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))

        with self.assertRaisesRegex(ValueError, "exact worktree scope"):
            claims.recover_stale_conflicts_for_operation(
                self.store,
                repository="r",
                session_id="ses_new",
                consumer_id="ses_new",
                scope={"kind": "repository"},
                reason="must remain operation-scoped",
                cause_event_reference={
                    "identity": "evt_operation_denial",
                    "sequence": 1,
                    "type": "authority.denied",
                },
            )

    def test_ordinary_acquisition_keeps_quiet_exclusive_scope_blocked(self):
        self.seed_session("ses_quiet", "active",
                          datetime.now(timezone.utc) - timedelta(hours=2))
        self.acquire_paths("ses_quiet", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        repository_claim = claims.acquire(
            self.store, repository="r", session_id="ses_quiet",
            consumer_id="ses_quiet", basis=claims.BASIS_EXPLICIT,
            reason="exclusive repository claim",
        )
        with self.assertRaises(claims.ClaimConflict) as raised:
            self.acquire_paths(
                "ses_new", ["out/gen.json"],
                basis=claims.BASIS_EXPLICIT, reason="ordinary request",
            )

        self.assertIn("not-recoverable", str(raised.exception))
        self.assertIn(
            repository_claim["claim_id"],
            claims.active_claims(self.store.read_claims()),
        )

    def test_expired_claim_needs_no_recovery(self):
        record = self.acquire_paths("ses_old", ["out/gen.json"], ttl_hours=24)
        # Age the record past TTL by rewriting it directly (durable log shape).
        expired = dict(record, expires_at=(datetime.now(timezone.utc)
                                           - timedelta(seconds=1)).isoformat(timespec="seconds"))
        store_records = self.store.read_claims()
        self.assertTrue(any(item["claim_id"] == record["claim_id"]
                            for item in store_records))
        import json as _json
        path = Path(self.temp.name) / "claims.jsonl"
        lines = [line for line in path.read_text().splitlines()
                 if _json.loads(line).get("identity") != record["identity"]]
        lines.append(_json.dumps(expired))
        path.write_text("\n".join(lines) + "\n")
        plain = self.acquire_paths("ses_new", ["out/gen.json"],
                                   basis=claims.BASIS_EXPLICIT, reason="after ttl")
        self.assertEqual(plain["status"], "held")

    def test_nested_scopes_supersede_every_overlapping_victim(self):
        # Two mutually disjoint victims nested inside one broader request.
        self.seed_session("ses_a", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        first = self.acquire_paths("ses_a", ["out/a.json"])
        self.seed_session("ses_b", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=4))
        second = self.acquire_paths("ses_b", ["out/b.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        record = self.acquire_paths("ses_new", ["out/a.json", "out/b.json"],
                                    basis=claims.BASIS_RECOVERY,
                                    reason="nested recovery")
        self.assertEqual(record["session_id"], "ses_new")
        self.assertEqual(len(record["provenance"]["recovered_from"]), 2)
        latest = claims._latest_by_identity(self.store.read_claims())
        by_id = {item["claim_id"]: item for item in latest.values()}
        self.assertEqual(by_id[first["claim_id"]]["status"], "superseded")
        self.assertEqual(by_id[second["claim_id"]]["status"], "superseded")
        holders = claims.holders(self.store.read_claims())["r"]
        self.assertEqual(len(holders), 1)
        self.assertEqual(holders[0]["session_id"], "ses_new")

    def test_broad_victim_narrows_to_requested_scope(self):
        self.seed_session("ses_wide", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        wide = claims.acquire(
            self.store, repository="r", session_id="ses_wide",
            consumer_id="ses_wide", basis=claims.BASIS_EXPLICIT,
            reason="whole checkout",
            scope={"kind": "worktree", "checkout": self.temp.name})
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        record = self.acquire_paths("ses_new", ["out/gen.json"],
                                    basis=claims.BASIS_RECOVERY,
                                    reason="narrow recovery")
        self.assertEqual(record["session_id"], "ses_new")
        latest = claims._latest_by_identity(self.store.read_claims())
        by_id = {item["claim_id"]: item for item in latest.values()}
        self.assertEqual(by_id[wide["claim_id"]]["status"], "superseded")

    def test_second_recovery_after_first_fails_safe(self):
        self.seed_session("ses_dead", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        self.acquire_paths("ses_dead", ["out/gen.json"])
        self.seed_session("ses_a", "active", datetime.now(timezone.utc))
        first = self.acquire_paths("ses_a", ["out/gen.json"],
                                   basis=claims.BASIS_RECOVERY, reason="winner")
        self.assertEqual(first["session_id"], "ses_a")
        self.seed_session("ses_b", "active", datetime.now(timezone.utc))
        with self.assertRaises(claims.ClaimConflict):
            self.acquire_paths("ses_b", ["out/gen.json"],
                               basis=claims.BASIS_RECOVERY, reason="loser")
        holders = claims.holders(self.store.read_claims())["r"]
        self.assertEqual(len(holders), 1)
        self.assertEqual(holders[0]["session_id"], "ses_a")

    def test_concurrent_recovery_has_exactly_one_winner(self):
        self.seed_session("ses_dead", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        self.acquire_paths("ses_dead", ["out/gen.json"])
        barrier = threading.Barrier(4)
        winners: list[str] = []
        failures: list[str] = []
        lock = threading.Lock()

        def attempt(index: int) -> None:
            session_id = f"ses_racer_{index}"
            self.seed_session(session_id, "active", datetime.now(timezone.utc))
            barrier.wait(timeout=30)
            try:
                self.acquire_paths(session_id, ["out/gen.json"],
                                   basis=claims.BASIS_RECOVERY,
                                   reason=f"racer {index}")
            except claims.ClaimConflict:
                with lock:
                    failures.append(session_id)
            else:
                with lock:
                    winners.append(session_id)

        threads = [threading.Thread(target=attempt, args=(index,))
                   for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(len(winners), 1, (winners, failures))
        self.assertEqual(len(failures), 3)
        holders = claims.holders(self.store.read_claims())["r"]
        self.assertEqual(len(holders), 1)
        self.assertEqual(holders[0]["session_id"], winners[0])

    def test_owner_renewal_defeats_inflight_recovery(self):
        self.seed_session("ses_owner", "active",
                          datetime.now(timezone.utc) - timedelta(hours=2))
        victim = self.acquire_paths("ses_owner", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        reads = {"count": 0}
        real_read = self.store.read_claims

        def renewing_read():
            reads["count"] += 1
            if reads["count"] == 2:
                # Owner renews after the contender reads generation but
                # before its stable claim snapshot.
                claims.acquire(self.store, repository="r", session_id="ses_owner",
                               consumer_id="ses_owner", basis=claims.BASIS_EXPLICIT,
                               reason="renew",
                               scope={"kind": "paths", "paths": ["out/gen.json"]})
            return real_read()

        self.store.read_claims = renewing_read  # type: ignore[method-assign]
        try:
            with self.assertRaises(claims.ClaimConflict) as raised:
                self.acquire_paths("ses_new", ["out/gen.json"],
                                   basis=claims.BASIS_RECOVERY,
                                   reason="raced recovery")
        finally:
            self.store.read_claims = real_read  # type: ignore[method-assign]
        self.assertIn("live", str(raised.exception))
        latest = claims._latest_by_identity(self.store.read_claims())
        by_id = {item["claim_id"]: item for item in latest.values()}
        self.assertEqual(by_id[victim["claim_id"]]["session_id"], "ses_owner")
        self.assertEqual(by_id[victim["claim_id"]]["status"], "held")

    def test_interrupted_recovery_before_commit_keeps_victim_and_retries(self):
        self.seed_session("ses_dead", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        victim = self.acquire_paths("ses_dead", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        real_batch = self.store.put_claim_batch

        def crashing_batch(batch, *, expected_generation):
            raise RuntimeError("crash before atomic recovery commit")

        self.store.put_claim_batch = crashing_batch  # type: ignore[method-assign]
        try:
            with self.assertRaisesRegex(RuntimeError, "before atomic recovery"):
                self.acquire_paths("ses_new", ["out/gen.json"],
                                   basis=claims.BASIS_RECOVERY, reason="doomed",
                                   request_id="recover-before-commit")
        finally:
            self.store.put_claim_batch = real_batch  # type: ignore[method-assign]
        self.assertEqual(
            claims.active_claims(self.store.read_claims())[victim["claim_id"]][
                "session_id"],
            "ses_dead",
        )
        recovered = self.acquire_paths(
            "ses_new", ["out/gen.json"], basis=claims.BASIS_RECOVERY,
            reason="retry", request_id="recover-before-commit")
        self.assertEqual(recovered["status"], "held")
        history = [item for item in self.store.read_claims()
                   if item["claim_id"] == victim["claim_id"]]
        self.assertEqual([item["status"] for item in
                          sorted(history, key=lambda item: item["version"])],
                         ["held", "superseded", "held"])

    def test_interrupted_recovery_after_commit_reads_back_same_claim(self):
        self.seed_session("ses_dead", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        victim = self.acquire_paths("ses_dead", ["out/gen.json"])
        self.seed_session("ses_new", "active", datetime.now(timezone.utc))
        real_batch = self.store.put_claim_batch
        interrupted = {"done": False}

        def commit_then_interrupt(batch, *, expected_generation):
            real_batch(batch, expected_generation=expected_generation)
            if not interrupted["done"]:
                interrupted["done"] = True
                raise RuntimeError("caller interrupted after atomic recovery commit")

        self.store.put_claim_batch = commit_then_interrupt  # type: ignore[method-assign]
        try:
            with self.assertRaisesRegex(RuntimeError, "after atomic recovery"):
                self.acquire_paths("ses_new", ["out/gen.json"],
                                   basis=claims.BASIS_RECOVERY, reason="handoff",
                                   request_id="recover-after-commit")
        finally:
            self.store.put_claim_batch = real_batch  # type: ignore[method-assign]

        recovered = self.acquire_paths(
            "ses_new", ["out/gen.json"], basis=claims.BASIS_RECOVERY,
            reason="handoff", request_id="recover-after-commit")
        history = [item for item in self.store.read_claims()
                   if item["claim_id"] == victim["claim_id"]]
        self.assertEqual(recovered["version"], 3)
        self.assertEqual([item["version"] for item in history], [1, 2, 3])
        self.assertEqual(
            [item["status"] for item in history],
            ["held", "superseded", "held"],
        )

    def test_claims_explain_reports_verdict(self):
        self.seed_session("ses_dead", "failed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        victim = self.acquire_paths("ses_dead", ["out/gen.json"])
        parsed = cli.build_parser().parse_args(
            ["claims", "ses_dead", "--explain", victim["claim_id"]])
        parsed.state_dir = self.temp.name
        parsed.persistence = "file"
        with mock.patch.object(cli, "out") as printed:
            self.assertEqual(cli.cmd_claims(parsed), 0)
        verdict = printed.call_args[0][0]
        self.assertEqual(verdict["verdict"], "recoverable")
        self.assertIn("failed", verdict["reason"])

    def test_repository_claim_page_exposes_liveness_and_recovery_operation(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        self.seed_session("ses_quiet", "active", now - timedelta(hours=3))
        self.acquire_paths("ses_quiet", ["out/quiet.json"])
        self.seed_session("ses_recent", "active", now)
        self.acquire_paths("ses_recent", ["out/recent.json"])

        parsed = cli.build_parser().parse_args([
            "claims", "ses_reader", "--repository", "r",
        ])
        parsed.state_dir = self.temp.name
        parsed.persistence = "file"
        with mock.patch.object(cli, "out") as printed:
            self.assertEqual(cli.cmd_claims(parsed), 0)

        page = printed.call_args.args[0]
        rows = {item["session_id"]: item for item in page["claims"]}
        quiet = rows["ses_quiet"]
        recent = rows["ses_recent"]
        self.assertTrue(quiet["live"])  # lease is unexpired, owner is stale
        self.assertEqual(quiet["owner_liveness"]["freshness"], "stale")
        self.assertEqual(
            quiet["owner_liveness"]["recovery_eligibility"], "recoverable",
        )
        self.assertEqual(
            quiet["owner_liveness"]["recommended_operation"],
            "retry-exact-scoped-acquisition",
        )
        self.assertEqual(recent["owner_liveness"]["freshness"], "active")
        self.assertEqual(recent["owner_liveness"]["recovery_eligibility"], "live")
        self.assertEqual(
            recent["owner_liveness"]["recommended_operation"],
            "use-disjoint-scope-or-wait",
        )
        self.assertEqual(page["owner_liveness_inspection"]["claims_not_inspected"], 0)
        self.assertEqual(page["owner_liveness_inspection"]["owner_sessions_inspected"], 2)
        self.assertTrue(
            page["owner_liveness_inspection"]["observed_at"].endswith("Z")
        )

    def test_repository_claim_liveness_query_caps_owner_session_reads(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for index in range(18):
            session_id = f"ses_owner_{index:02d}"
            self.seed_session(session_id, "active", now)
            self.acquire_paths(session_id, [f"out/{index:02d}.json"])

        parsed = cli.build_parser().parse_args([
            "claims", "ses_reader", "--repository", "r", "--limit", "32",
        ])
        parsed.state_dir = self.temp.name
        parsed.persistence = "file"
        with mock.patch.object(cli, "out") as printed:
            self.assertEqual(cli.cmd_claims(parsed), 0)

        page = printed.call_args.args[0]
        inspection = page["owner_liveness_inspection"]
        self.assertEqual(inspection["owner_sessions_inspected"], 16)
        self.assertEqual(inspection["claims_not_inspected"], 2)
        self.assertEqual(inspection["owner_session_limit"], 16)
        self.assertEqual(
            sum(
                item["owner_liveness"]["inspection_status"]
                == "inspection-limit-reached"
                for item in page["claims"]
            ),
            2,
        )

    def test_claims_explain_unknown_id_fails(self):
        parsed = cli.build_parser().parse_args(
            ["claims", "ses_dead", "--explain", "claim:r:paths:deadbeefcafe"])
        parsed.state_dir = self.temp.name
        parsed.persistence = "file"
        with mock.patch.object(cli, "out"):
            self.assertNotEqual(cli.cmd_claims(parsed), 0)

    def test_recovery_survives_store_restart(self):
        self.seed_session("ses_dead", "completed",
                          datetime.now(timezone.utc) - timedelta(minutes=5))
        self.acquire_paths("ses_dead", ["out/gen.json"])
        reopened = open_store(self.temp.name, "file")
        reopened.save_snapshot("ses_new", _snapshot("ses_new", "active"))
        reopened.put_event("ses_new", 1, _event(
            1, datetime.now(timezone.utc).isoformat(timespec="seconds")))
        record = claims.acquire(
            reopened, repository="r", session_id="ses_new",
            consumer_id="ses_new", basis=claims.BASIS_RECOVERY,
            reason="after restart",
            scope={"kind": "paths", "paths": ["out/gen.json"]})
        self.assertEqual(record["session_id"], "ses_new")


class ClaimDiscoveryTests(RecoveryFixture):
    def _query(self, *options: str) -> dict:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
            code = cli.main([
                "--persistence", "file", "--state-dir", self.temp.name,
                "claims", "ses_reader", *options,
            ])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        return json.loads(stdout.getvalue())

    def test_expired_lease_projection_preserves_record(self):
        c = claims.acquire(self.store, repository="r", session_id="ses_owner",
                           consumer_id="agent", basis=claims.BASIS_EXPLICIT, reason="test")
        future = datetime.now(timezone.utc) + timedelta(days=2)
        with mock.patch.object(claims, "datetime", wraps=datetime) as clock:
            clock.now.return_value = future
            args = cli.build_parser().parse_args([
                "--persistence", "file", "--state-dir", self.temp.name, "claims", "ses_reader",
            ])
            with mock.patch.object(cli, "out") as output:
                self.assertEqual(cli.cmd_claims(args), 0)
            page = output.call_args.args[0]
        self.assertEqual(page["expired_count"], 1)
        self.assertEqual(page["live_count"], 0)
        self.assertEqual(page["claims"][0]["effective_status"], "expired")
        self.assertEqual(page["claims"][0]["status"], "held")
        self.assertEqual(page["claims"][0]["version"], c["version"])

    def test_default_claim_discovery_returns_bounded_current_state(self):
        current = claims.acquire(
            self.store, repository="r", session_id="ses_owner_0",
            consumer_id="owner-0", basis=claims.BASIS_EXPLICIT,
            reason="current scope",
        )
        owner = "ses_owner_0"
        for index in range(20):
            claims.release(
                self.store, session_id=owner,
                claim_id=current["claim_id"],
            )
            owner = f"ses_owner_{index + 1}"
            current = claims.acquire(
                self.store, repository="r", session_id=owner,
                consumer_id=f"owner-{index + 1}",
                basis=claims.BASIS_EXPLICIT, reason="current scope",
            )
        other = claims.acquire(
            self.store, repository="s", session_id="ses_other",
            consumer_id="other", basis=claims.BASIS_EXPLICIT,
            reason="independent current scope",
        )

        first = self._query("--limit", "1")
        second = self._query("--offset", "1", "--limit", "1")

        self.assertEqual(
            first["schema_version"], "mncs.environment.claim-current-page/1",
        )
        self.assertEqual(first["total"], 2)
        self.assertEqual(first["history_record_count"], 42)
        self.assertEqual(first["history_status"], "omitted; use --history")
        self.assertEqual(first["next_offset"], 1)
        self.assertEqual(first["returned_count"], 1)
        self.assertFalse(first["response_budget_truncated"])
        self.assertEqual(len(first["claims"]), 1)
        self.assertEqual(first["claims"][0]["claim_id"], current["claim_id"])
        self.assertTrue(first["claims"][0]["live"])
        self.assertEqual(second["claims"][0]["claim_id"], other["claim_id"])
        self.assertIsNone(second["next_offset"])

    def test_full_claim_history_is_explicit_and_version_paginated(self):
        first = claims.acquire(
            self.store, repository="r", session_id="ses_owner_a",
            consumer_id="owner-a", basis=claims.BASIS_EXPLICIT,
            reason="first state",
        )
        claims.release(
            self.store, session_id="ses_owner_a", claim_id=first["claim_id"],
        )
        current = claims.acquire(
            self.store, repository="r", session_id="ses_owner_b",
            consumer_id="owner-b", basis=claims.BASIS_EXPLICIT,
            reason="current state",
        )

        latest_page = self._query("--history", "--limit", "1")
        older_page = self._query(
            "--history", "--offset", "1", "--limit", "2",
        )

        self.assertEqual(
            latest_page["schema_version"], "mncs.environment.claim-history-page/1",
        )
        self.assertEqual(
            latest_page["order"],
            "claim-id-ascending-version-descending",
        )
        self.assertEqual(latest_page["total"], 3)
        self.assertEqual(latest_page["next_offset"], 1)
        self.assertEqual(latest_page["claims"][0]["claim_id"], current["claim_id"])
        self.assertTrue(latest_page["claims"][0]["latest"])
        self.assertEqual(older_page["claims"][0]["status"], "released")
        self.assertFalse(older_page["claims"][0]["latest"])
        self.assertEqual(older_page["claims"][1]["status"], "held")
        self.assertFalse(older_page["claims"][1]["latest"])
        self.assertIsNone(older_page["next_offset"])

        one_claim_history = self._query(
            "--history", "--claim-id", first["claim_id"], "--limit", "2",
        )
        self.assertEqual(one_claim_history["total"], 3)
        self.assertEqual(
            [item["version"] for item in one_claim_history["claims"]],
            [current["version"], 2],
        )
        self.assertEqual(one_claim_history["next_offset"], 2)


if __name__ == "__main__":
    unittest.main()
