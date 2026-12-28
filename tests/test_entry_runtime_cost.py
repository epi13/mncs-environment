"""Admission can overlap another entry, never canonical Store selection."""
import os
from unittest.mock import Mock

import pytest

from mncs_env import entry, store_backend as backend


def test_cache_is_scoped_to_owner_or_state(monkeypatch, tmp_path):
    monkeypatch.setenv("MNCS_STORE_ARTIFACT_CACHE", "/ambient")
    for root in ("", "relative"):
        monkeypatch.setenv("MNCS_NATIVE_APPLICATION_CACHE_DIR", root)
        assert backend.store_cache_dir(tmp_path) == tmp_path / "provider-cache/mncs-store"
    monkeypatch.setenv("MNCS_NATIVE_APPLICATION_CACHE_DIR", str(tmp_path / "native"))
    assert backend.store_cache_dir(tmp_path) == tmp_path / "native/mncs-store"


@pytest.mark.parametrize("abort", [False, True])
def test_preparation_admits_only_runtime_and_always_closes(monkeypatch, tmp_path, abort):
    runtime = {key: str(tmp_path / key) for key in backend._STORE_RUNTIME_KEYS}
    monkeypatch.setenv("MNCS_NATIVE_APPLICATION_CACHE_DIR", str(tmp_path / "native"))
    monkeypatch.setenv("MNCS_STORE_ARTIFACT", "/ambient")
    monkeypatch.setattr(backend, "_load_store_api", Mock(return_value=(Mock(), None, None)))
    import sys
    mncs_store = Mock()
    monkeypatch.setitem(sys.modules, "mncs_store", mncs_store)
    session = Mock()
    def admit():
        assert "MNCS_STORE_ARTIFACT" not in os.environ
        assert os.environ["MNCS_STORE_ARTIFACT_CACHE"] == str(tmp_path / "native/mncs-store")
        return session
    monkeypatch.setattr(mncs_store, "StoreSession", admit)
    try:
        with backend.prepare_store_runtime(tmp_path, "selected", runtime) as prepared:
            assert prepared is session
            assert os.environ["MNCS_STORE_ARTIFACT"] == "/ambient"
            backend._load_store_api.return_value[0].assert_not_called()
            if abort:
                raise entry.EntryError("busy", "entry-busy")
    except entry.EntryError:
        assert abort
    session.close.assert_called_once_with()


def test_default_binding_redirects_only_with_owner_cache(tmp_path, monkeypatch):
    monkeypatch.delenv("MNCS_NATIVE_APPLICATION_CACHE_DIR", raising=False)
    monkeypatch.setenv("MNCS_STORE_ARTIFACT_CACHE", "/standalone")
    with backend._selected_store_runtime(None, backend.store_cache_dir(tmp_path)):
        assert os.environ["MNCS_STORE_ARTIFACT_CACHE"] == "/standalone"
    monkeypatch.setenv("MNCS_NATIVE_APPLICATION_CACHE_DIR", str(tmp_path))
    with backend._selected_store_runtime(None, backend.store_cache_dir(tmp_path)):
        assert os.environ["MNCS_STORE_ARTIFACT_CACHE"] == str(tmp_path / "mncs-store")
    assert os.environ["MNCS_STORE_ARTIFACT_CACHE"] == "/standalone"


def test_prepared_session_is_borrowed_only_for_existing_store(monkeypatch, tmp_path):
    store = Mock()
    store.return_value.recovery_result = None
    monkeypatch.setattr(backend, "_load_store_api", lambda _: (store, None, None))
    session = Mock()
    path = tmp_path / "store"
    path.mkdir()
    (path / "head").touch()
    opened = entry.open_store(tmp_path, prepared_session=session)
    store.assert_called_once_with(path, read_only=True, session=session)
    opened.close()
    session.close.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
def test_authenticated_admission_precedes_lock_but_state_never_does(tmp_path, monkeypatch, changed):
    from contextlib import contextmanager

    events = []
    (tmp_path / "store").mkdir()
    (tmp_path / "store/head").touch()
    token = object()
    selected = ("package", {"runtime": "selected"})
    monkeypatch.setattr(entry, "_selected_store_binding", Mock(side_effect=[
        selected, ("other", selected[1]) if changed else selected,
    ]))

    @contextmanager
    def prepare(state, package, runtime):
        events.append("admit")
        try:
            yield token
        finally:
            events.append("close")

    @contextmanager
    def lock(*args, wait_seconds):
        assert wait_seconds == entry.AUTHENTICATED_ENTRY_WAIT_SECONDS
        events.append("lock")
        try:
            yield {}
        finally:
            events.append("unlock")

    def observe(*args, **kwargs):
        assert kwargs["prepared_session"] is token
        events.append("state")
        raise entry.EntryError("stop after opening", "test-stop")

    monkeypatch.setattr(backend, "prepare_store_runtime", prepare)
    monkeypatch.setattr(entry, "entry_lock", lock)
    monkeypatch.setattr(entry, "open_store", observe)
    with pytest.raises(entry.EntryError) as raised:
        entry.enter(definition={"goal": "test"}, definition_path=None,
                    workspace_root=str(tmp_path), state_dir=tmp_path, backend="store",
                    consumer_id="test", consumer_kind="agent", authenticated_principal_id="owner",
                    campaign_id="cmp_test")
    assert raised.value.diagnostics["code"] == ("store-runtime-changed" if changed else "test-stop")
    assert events == ["admit", "lock"] + ([] if changed else ["state"]) + ["unlock", "close"]
