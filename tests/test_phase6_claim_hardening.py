"""Phase VI-E hardening tests for claim ordering, project anchors, and --live-only."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from mncs_env import claims, cli
from mncs_env.session_store import open_store


class Phase6ClaimHardeningTests(unittest.TestCase):
    def test_superseded_expired_claim_reports_superseded_not_expired(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        record = {
            "claim_id": "clm_sup1",
            "version": 2,
            "session_id": "ses_old",
            "repository": "demo",
            "status": claims.STATUS_SUPERSEDED,
            "acquired_at": (now - timedelta(days=5)).isoformat(timespec="seconds"),
            "expires_at": (now - timedelta(days=4)).isoformat(timespec="seconds"),
            "scope": {"kind": "paths", "paths": ["a.py"]},
        }
        self.assertEqual(claims.liveness(record, None, now=now), claims.STATUS_SUPERSEDED)
        verdict = claims.classify(record, {"known": True, "lifecycle": "completed"}, now=now)
        self.assertEqual(verdict["verdict"], claims.STATUS_SUPERSEDED)

    def test_unrecognized_expired_status_fails_closed(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        record = {
            "claim_id": "clm_unk1",
            "version": 1,
            "session_id": "ses_x",
            "repository": "demo",
            "status": "corrupted-state",
            "acquired_at": (now - timedelta(days=5)).isoformat(timespec="seconds"),
            "expires_at": (now - timedelta(days=4)).isoformat(timespec="seconds"),
            "scope": {"kind": "paths", "paths": ["a.py"]},
        }
        self.assertEqual(claims.liveness(record, None, now=now), "corrupted-state")
        verdict = claims.classify(record, {"known": True, "lifecycle": "active"}, now=now)
        self.assertEqual(verdict["verdict"], "not-recoverable")

    def test_claims_cli_live_only_filters_expired_and_preserves_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mncs-p6-claims-") as td:
            store = open_store(td, "file")
            past = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(timespec="seconds")
            past_acq = (datetime.now(timezone.utc) - timedelta(hours=36)).isoformat(timespec="seconds")
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            fut = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat(timespec="seconds")
            store.save_snapshot("ses_a", {"session_id": "ses_a", "lifecycle": "active", "lifecycle_history": [{"state": "active", "at": now_iso}]})
            store.put_claim({
                "claim_id": "clm_exp",
                "version": 1,
                "session_id": "ses_a",
                "consumer_id": "c",
                "repository": "repo1",
                "status": "held",
                "basis": claims.BASIS_EXPLICIT,
                "reason": "old",
                "acquired_at": past_acq,
                "expires_at": past,
                "scope": {"kind": "paths", "paths": ["old.py"]},
            })
            store.put_claim({
                "claim_id": "clm_live",
                "version": 1,
                "session_id": "ses_a",
                "consumer_id": "c",
                "repository": "repo1",
                "status": "held",
                "basis": claims.BASIS_EXPLICIT,
                "reason": "active",
                "acquired_at": now_iso,
                "expires_at": fut,
                "scope": {"kind": "paths", "paths": ["new.py"]},
            })
            # Default preserves expired claim with explicit effective_status='expired'
            buf_def = io.StringIO()
            with redirect_stdout(buf_def):
                rc = cli.main(["--state-dir", td, "--persistence", "file", "claims", "ses_a"])
            self.assertEqual(rc, 0)
            page_def = json.loads(buf_def.getvalue())
            self.assertEqual(page_def["total"], 2)
            self.assertEqual(page_def["live_count"], 1)
            self.assertEqual(page_def["expired_count"], 1)
            self.assertEqual(page_def["projected_effective_held_count"], 1)
            self.assertEqual(page_def["stale_held_count"], 1)

            # --live-only returns strictly live claims
            buf_live = io.StringIO()
            with redirect_stdout(buf_live):
                rc2 = cli.main(["--state-dir", td, "--persistence", "file", "claims", "ses_a", "--live-only"])
            self.assertEqual(rc2, 0)
            page_live = json.loads(buf_live.getvalue())
            self.assertEqual(page_live["total"], 1)
            self.assertEqual(page_live["expired_count"], 0)
            self.assertEqual(page_live["claims"][0]["claim_id"], "clm_live")
            self.assertTrue(page_live["live_only"])

    def test_sessions_project_claim_anchor_without_branch_does_not_keyerror(self) -> None:
        src = Path(__file__).resolve().parents[1] / "mncs_env" / "sessions.py"
        text = src.read_text(encoding="utf-8")
        self.assertIn('expected_branch=owned_scope.get("branch")', text)
        self.assertNotIn('expected_branch=owned_scope["branch"]', text)
