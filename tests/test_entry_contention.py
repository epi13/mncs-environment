"""Bounded authenticated waiting and help for stale operation listings."""
from types import SimpleNamespace

import pytest

from mncs_env import entry, sessions


def test_authenticated_help_names_exact_session_and_short_outcome(tmp_path):
    session = SimpleNamespace(snapshot={"authenticated_principal_id": "owner", "lifecycle": "active"},
                              session_id="ses_example", state_dir=tmp_path, store=None)
    help = sessions.Session.actions(session)["complete"]
    assert help["operation"] == "complete"
    assert help["arguments"] == {"session_id": "ses_example", "outcome": "completed"}
    assert "argv" not in help
    assert "summary" in help["optional"]
    session.snapshot["lifecycle"] = "completed"
    assert "complete" not in sessions.Session.actions(session)
    session.snapshot = {"lifecycle": "active"}
    assert "complete" not in sessions.Session.actions(session)


@pytest.mark.parametrize("release", [18.3, 34.2, None])
def test_authenticated_wait_absorbs_measured_bursts_without_spinning(tmp_path, monkeypatch, release):
    clock = [0.0]
    attempts = []
    def acquire(handle, flags):
        if flags == entry.fcntl.LOCK_UN:
            return
        assert flags == entry.fcntl.LOCK_EX | entry.fcntl.LOCK_NB
        attempts.append(clock[0])
        if release is None or clock[0] < release:
            raise BlockingIOError
    monkeypatch.setattr(entry.fcntl, "flock", acquire)
    monkeypatch.setattr(entry, "time", SimpleNamespace(
        monotonic=lambda: clock[0], sleep=lambda delay: clock.__setitem__(0, clock[0]+delay)))
    lock = entry.entry_lock(tmp_path, "store", wait_seconds=entry.AUTHENTICATED_ENTRY_WAIT_SECONDS)
    if release is None:
        with pytest.raises(entry.EntryError) as raised:
            with lock:
                pytest.fail("never take over an existing lock")
        assert raised.value.diagnostics["publication_completed"] is False
        assert clock[0] == entry.AUTHENTICATED_ENTRY_WAIT_SECONDS
    else:
        with lock as info:
            assert release <= info["waited_seconds"] <= release + 0.26
    assert len(attempts) < 6 * clock[0]
    assert entry.ENTRY_LOCK_WAIT_SECONDS == 15.0
