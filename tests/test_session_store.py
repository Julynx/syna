"""Tests for durable web sessions, chat ownership, and switch metadata."""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.session_store import (
    DEFAULT_CHAT_TITLE,
    SessionStore,
    make_auto_title,
    uploads_volume_name,
    workspace_volume_name,
)


def _new_store():
    temp = tempfile.TemporaryDirectory()
    return temp, SessionStore(Path(temp.name) / "sessions.sqlite3")


def test_store_creates_owned_chats_and_per_chat_volume_names():
    temp, store = _new_store()
    try:
        chat_a = store.create_chat("client-a")
        chat_b = store.create_chat("client-b")
        chats = store.list_chats("client-a")
        assert [chat["chat_id"] for chat in chats] == [chat_a["chat_id"]]
        assert [chat["chat_id"] for chat in store.list_chats("client-b")] == [
            chat_b["chat_id"]
        ]
        assert chat_a["workspace_volume"] == workspace_volume_name(chat_a["chat_id"])
        assert chat_a["workspace_volume"] != chat_b["workspace_volume"]
        assert chat_a["uploads_volume"] == uploads_volume_name(chat_a["chat_id"])
        assert chat_a["title"] == DEFAULT_CHAT_TITLE
        assert chats[0]["active"] is True
        assert store.get_chat("client-a", chat_b["chat_id"]) is None
    finally:
        store.close()
        temp.cleanup()


def test_events_are_ordered_persisted_and_rewindable():
    temp, store = _new_store()
    try:
        chat = store.create_chat("client")
        chat_id = chat["chat_id"]
        store.append_event(
            chat_id, {"type": "user_message", "id": "m1", "content": "one"}
        )
        store.append_event(chat_id, {"type": "model_message", "content": "answer"})
        store.append_event(
            chat_id, {"type": "user_message", "id": "m2", "content": "two"}
        )
        store.append_event(chat_id, {"type": "model_message", "content": "later"})
        events = store.load_events(chat_id)
        assert [event["event_seq"] for event in events] == [1, 2, 3, 4]
        assert store.rewind_events(chat_id, "m2") == 3
        remaining = store.load_events(chat_id)
        assert [event["content"] for event in remaining] == ["one", "answer"]
        assert store.rewind_events(chat_id, "m1") == 1
        assert store.load_events(chat_id) == []
    finally:
        store.close()
        temp.cleanup()


def test_transcript_round_trips_through_sqlite():
    temp, store = _new_store()
    try:
        chat = store.create_chat("client")
        state = {
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ],
            "rewind_points": [],
            "user_message_seq": 1,
        }
        store.save_transcript(chat["chat_id"], state)
        reopened = SessionStore(store.path)
        try:
            assert reopened.load_transcript(chat["chat_id"]) == state
        finally:
            reopened.close()
    finally:
        store.close()
        temp.cleanup()


def test_interrupted_turn_is_marked_once_after_store_reopen():
    temp, store = _new_store()
    try:
        chat = store.create_chat("client")
        chat_id = chat["chat_id"]
        store.begin_turn(chat_id)
        store.close()
        reopened = SessionStore(store.path)
        try:
            assert reopened.recover_interrupted_turns() == [chat_id]
            assert reopened.recover_interrupted_turns() == []
            events = reopened.load_events(chat_id)
            assert len(events) == 1
            assert events[0]["type"] == "error"
            assert "interrupted" in events[0]["text"].lower()
        finally:
            reopened.close()
    finally:
        if store._conn is not None:
            store.close()
        temp.cleanup()


def test_auto_title_is_first_message_derived_and_never_overwrites_rename():
    temp, store = _new_store()
    try:
        chat = store.create_chat("client")
        chat_id = chat["chat_id"]
        long_text = "Fix the deployment pipeline\nwith extra details in a second line"
        derived = store.auto_title(chat_id, long_text)
        assert derived == make_auto_title(long_text)
        assert derived is not None and len(derived) <= 64
        assert store.auto_title(chat_id, "A later message") is None

        manual = store.create_chat("client")
        assert store.rename_chat("client", manual["chat_id"], "My name") is True
        assert store.auto_title(manual["chat_id"], "First message") is None
        assert store.get_chat("client", manual["chat_id"])["title"] == "My name"
        assert store.rename_chat("client", manual["chat_id"], "   ") is False
    finally:
        store.close()
        temp.cleanup()


def test_frozen_messages_keep_order_and_complete_their_queue_lifecycle():
    temp, store = _new_store()
    try:
        chat = store.create_chat("client")
        chat_id = chat["chat_id"]
        store.add_frozen_message(chat_id, "m1", "first")
        store.add_frozen_message(chat_id, "m2", "second")
        store.add_frozen_message(chat_id, "m1", "duplicate")
        frozen = store.list_frozen(chat_id)
        assert [(item["id"], item["content"]) for item in frozen] == [
            ("m1", "first"),
            ("m2", "second"),
        ]
        assert store.frozen_message_already_seen(chat_id, "m2") is True
        assert store.pop_frozen(chat_id, "m1")["content"] == "first"
        assert [item["id"] for item in store.list_frozen(chat_id)] == ["m2"]
    finally:
        store.close()
        temp.cleanup()


def test_client_switch_and_delete_keep_other_clients_isolated():
    temp, store = _new_store()
    try:
        first = store.create_chat("one")
        first_extra = store.create_chat("one")
        second = store.create_chat("two")
        assert store.set_active_chat("one", first_extra["chat_id"]) is True
        removed_inactive = store.delete_chat("one", first["chat_id"])
        assert removed_inactive["chat_id"] == first["chat_id"]
        assert store.get_active_chat("one")["chat_id"] == first_extra["chat_id"], (
            "deleting an inactive chat must not change the active selection"
        )
        assert store.set_active_chat("one", second["chat_id"]) is False
        removed = store.delete_chat("one", first_extra["chat_id"])
        assert removed["chat_id"] == first_extra["chat_id"]
        assert store.get_active_chat("one") is None
        assert store.get_chat("two", second["chat_id"]) is not None
        assert store.list_chats("one") == []
    finally:
        store.close()
        temp.cleanup()


def test_switch_serialization_and_fake_runtime_isolation(monkeypatch):
    """A switch retires the old runtime and creates a fresh one for the target."""
    import syna.server as server_module

    temp, store = _new_store()
    old_store = server_module._session_store
    old_sessions = server_module._sessions
    server_module._session_store = store
    server_module._sessions = {}

    class FakeSession:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.messages = []
            self.rewind_points = {}
            self.runtime_key = "fake-runtime"
            self.cancelled = False
            self.closed = False

        def export_state(self):
            return {
                "messages": self.messages,
                "rewind_points": [],
                "user_message_seq": 0,
            }

        def import_state(self, state):
            self.messages = state.get("messages", [])
            return True

        def cancel(self, reason="user interrupt"):
            self.cancelled = True

        def close(self):
            self.closed = True

        def take_injections(self):
            return []

        def clear_rewind_points(self):
            pass

        def request_switch_stop(self):
            self.switch_stopped = True

        def clear_switch_stop(self):
            pass

    class FakeRecord(server_module.SessionRecord):
        def _start_container(self):
            self.container_starting = False
            self.container_ready.set()

    monkeypatch.setattr(server_module, "AgentSession", FakeSession)
    monkeypatch.setattr(
        server_module.SessionRecord,
        "_start_container",
        FakeRecord._start_container,
    )
    try:
        first = store.create_chat("client")
        second = store.create_chat("client")
        store.set_active_chat("client", first["chat_id"])
        runtime = server_module.get_or_create_session("client")
        assert runtime.chat_id == first["chat_id"]
        switched = server_module._switch_to_chat("client", second["chat_id"])
        assert switched.chat_id == second["chat_id"]
        assert switched is not runtime
        assert server_module._sessions["client"] is switched
        assert runtime.fenced.is_set()
        assert runtime.worker.is_alive() is False
        assert store.get_active_chat("client")["chat_id"] == second["chat_id"]
        switched.teardown()
        switched.worker.join(timeout=3)
    finally:
        for record in list(server_module._sessions.values()):
            record.teardown()
            record.worker.join(timeout=3)
        server_module._session_store = old_store
        server_module._sessions = old_sessions
        store.close()
        temp.cleanup()


def test_create_container_passes_only_its_chat_volumes(monkeypatch):
    """Per-chat volumes must reach Docker as bind mappings, not be ignored."""
    import syna.state as state_module
    from syna import pod_init

    seen = {}
    pod = object()

    class FakeClient:
        def run_container(self, image, **kwargs):
            seen["image"] = image
            seen.update(kwargs)
            return pod

    monkeypatch.setattr(state_module, "client", FakeClient())
    monkeypatch.setattr(state_module, "_rewind_snapshot", lambda container: None)
    monkeypatch.setattr(pod_init, "run_pod_init_steps", lambda container: {})
    monkeypatch.setattr(
        pod_init, "record_init_results", lambda container, results: None
    )
    monkeypatch.setattr(pod_init, "copy_shared_dir", lambda container: None)

    volumes = {"syna-chat-a-workspace": "/workspace"}
    result = state_module.create_container(
        volumes=volumes,
        name="syna-a",
        labels={"syna.chat": "a"},
        copy_shared=False,
    )
    assert result is pod
    assert seen["volumes"] == volumes
    assert seen["name"] == "syna-a"
    assert seen["Labels"] == {"syna.chat": "a"}
    assert seen["HostConfig"]


def test_startup_cleanup_removes_only_managed_containers(monkeypatch):
    import syna.state as state_module

    removed = []

    class FakeContainer:
        def __init__(self, labels):
            self.attrs = {"Labels": labels}

    class FakeClient:
        def list_containers(self, show_all=False):
            assert show_all is True
            return [
                FakeContainer({"syna.managed": "true", "syna.chat": "one"}),
                FakeContainer({"other": "true"}),
                FakeContainer({"syna.managed": "true", "syna.chat": "two"}),
            ]

    monkeypatch.setattr(state_module, "client", FakeClient())
    monkeypatch.setattr(
        state_module, "destroy_container", lambda container: removed.append(container)
    )
    assert state_module.cleanup_managed_containers() == 2
    assert {container.attrs["Labels"]["syna.chat"] for container in removed} == {
        "one",
        "two",
    }


def test_tab_lease_stays_with_one_tab_until_explicit_takeover(monkeypatch):
    import queue

    import syna.server as server_module

    monkeypatch.setattr(server_module, "_tab_leases", {})
    assert server_module._acquire_tab_lease("client", "tab-a") is True
    assert server_module._acquire_tab_lease("client", "tab-b") is False
    subscriber = queue.Queue()
    assert (
        server_module._attach_tab_connection("client", "tab-a", "conn-a", subscriber)
        is None
    )
    server_module._acquire_tab_lease("client", "tab-b", takeover=True)
    assert subscriber.get_nowait() == {"type": "tab_locked"}
    assert server_module._tab_is_current("client", "tab-b") is True
    assert server_module._tab_is_current("client", "tab-a") is False
    server_module._detach_tab_connection("client", "tab-a", "conn-a")
    assert server_module._tab_is_current("client", "tab-b") is True


def main():
    run_suite(
        [
            test_store_creates_owned_chats_and_per_chat_volume_names,
            test_events_are_ordered_persisted_and_rewindable,
            test_transcript_round_trips_through_sqlite,
            test_interrupted_turn_is_marked_once_after_store_reopen,
            test_auto_title_is_first_message_derived_and_never_overwrites_rename,
            test_frozen_messages_keep_order_and_complete_their_queue_lifecycle,
            test_client_switch_and_delete_keep_other_clients_isolated,
            test_create_container_passes_only_its_chat_volumes,
            test_startup_cleanup_removes_only_managed_containers,
            test_tab_lease_stays_with_one_tab_until_explicit_takeover,
            test_switch_serialization_and_fake_runtime_isolation,
        ]
    )


if __name__ == "__main__":
    main()
