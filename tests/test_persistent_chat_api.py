"""API and runtime tests for persistent chats and session switching.

The model and container boundaries are faked; SQLite, ownership checks,
event persistence, and the real SessionRecord lifecycle are exercised.
"""

import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite
from fastapi.testclient import TestClient

import syna.server as server_module
from syna.session_store import SessionStore


class FakeAgentSession:
    """Minimal real-protocol stand-in for the model runtime."""

    instances: ClassVar[list] = []

    def __init__(self, on_event=None, session_id=None, **_kwargs):
        self.on_event = on_event or (lambda _event: None)
        self.session_id = session_id
        self.messages = [{"role": "system", "content": "fake"}]
        self.rewind_points = {}
        self.runtime_key = "fake-" + str(session_id)
        self.instructions = {}
        self.turn_started = threading.Event()
        self.hold_turn = threading.Event()
        self.hold_turn.set()
        self.turn_count = 0
        self.cancelled = False
        self.switch_requested = False
        FakeAgentSession.instances.append(self)

    def set_allegro(self, enabled):
        self.instructions["allegro"] = enabled

    def run_turn(self, user_text, rewind=None):
        self.turn_count += 1
        self.turn_started.set()
        self.on_event({"type": "status", "text": "Thinking..."})
        if not self.hold_turn.wait(10):
            return
        if self.cancelled or self.switch_requested:
            return
        self.messages.append({"role": "user", "content": user_text})
        answer = "reply: " + user_text
        self.messages.append({"role": "assistant", "content": answer})
        self.on_event({"type": "model_message", "content": answer})

    def cancel(self, reason="user interrupt"):
        self.cancelled = True

    def request_switch_stop(self):
        self.switch_requested = True

    def clear_switch_stop(self):
        self.switch_requested = False

    def clear_cancel(self):
        self.cancelled = False

    def close(self):
        pass

    def export_state(self):
        return {
            "messages": self.messages,
            "rewind_points": [],
            "user_message_seq": 0,
        }

    def import_state(self, state):
        self.messages = state.get("messages", [])
        return True

    def take_injections(self):
        return []

    def queue_injection(self, item):
        return None

    def withdraw_injection(self, item_id):
        return None

    def clear_rewind_points(self):
        self.rewind_points.clear()


class FakeContainer:
    def __init__(self):
        self.destroyed = False


def _setup(monkeypatch):
    temp = tempfile.TemporaryDirectory()
    store = SessionStore(Path(temp.name) / "sessions.sqlite3")
    monkeypatch.setattr(server_module, "_session_store", store)
    monkeypatch.setattr(server_module, "_sessions", {})
    monkeypatch.setattr(server_module, "_tab_leases", {})
    monkeypatch.setattr(server_module, "AgentSession", FakeAgentSession)
    monkeypatch.setattr(server_module, "destroy_container", lambda container: None)
    removed_volumes = []
    monkeypatch.setattr(
        server_module,
        "remove_volume",
        lambda name: removed_volumes.append(name) or True,
    )

    def fake_start(self):
        self.container = FakeContainer()
        self.container_ready.set()
        self.container_starting = False

    monkeypatch.setattr(server_module.SessionRecord, "_start_container", fake_start)
    FakeAgentSession.instances = []

    def cleanup():
        for record in list(server_module._sessions.values()):
            record.teardown()
            record.worker.join(timeout=3)
        current = getattr(server_module, "_session_store", None)
        if current is not None and current is not store:
            current.close()
        store.close()
        temp.cleanup()

    return store, cleanup


def test_http_chat_lifecycle_persists_chat_metadata(monkeypatch):
    store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        initial = client.get("/api/sessions/api-client/chats")
        assert initial.status_code == 200
        assert initial.json()["chats"] == []

        created = client.post(
            "/api/sessions/api-client/chats",
            json={"command_id": "create-1"},
        )
        assert created.status_code == 200, created.text
        first = created.json()["chat"]
        assert first["title"] == "New session"
        assert first["active"] is True

        renamed = client.patch(
            f"/api/sessions/api-client/chats/{first['id']}",
            json={"title": "Deployment"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["chat"]["title"] == "Deployment"

        second_response = client.post(
            "/api/sessions/api-client/chats",
            json={"command_id": "create-2"},
        )
        assert second_response.status_code == 200
        second = second_response.json()["chat"]
        listed = client.get("/api/sessions/api-client/chats").json()
        assert {chat["id"] for chat in listed["chats"]} == {
            first["id"],
            second["id"],
        }
        assert listed["active_chat_id"] == second["id"]

        switched = client.post(f"/api/sessions/api-client/chats/{first['id']}/activate")
        assert switched.status_code == 200
        assert switched.json()["active_chat_id"] == first["id"]
        assert store.get_active_chat("api-client")["chat_id"] == first["id"]

        deleted = client.delete(f"/api/sessions/api-client/chats/{second['id']}")
        assert deleted.status_code == 200
        remaining = client.get("/api/sessions/api-client/chats").json()
        assert [chat["id"] for chat in remaining["chats"]] == [first["id"]]
    finally:
        cleanup()


def test_websocket_turn_persists_history_title_and_reconnects(monkeypatch):
    store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        with client.websocket_connect("/ws/ws-client") as ws:
            assert ws.receive_json()["type"] == "history_done"
            assert ws.receive_json()["type"] == "ready"
            ws.send_json(
                {
                    "type": "message",
                    "id": "message-1",
                    "content": "A long first message for naming",
                }
            )
            events = []
            while True:
                event = ws.receive_json()
                events.append(event)
                if event.get("type") in {"model_message", "error"}:
                    break
            types = [event["type"] for event in events]
            assert "session_title" in types, types
            assert "user_message" in types, types
            assert any(
                event.get("type") == "model_message"
                and event.get("content") == "reply: A long first message for naming"
                for event in events
            )

        chat = store.get_active_chat("ws-client")
        assert chat["title"] == "A long first message for naming"
        assert store.load_events(chat["chat_id"])
        transcript = store.load_transcript(chat["chat_id"])
        assert transcript and any(
            item.get("content") == "A long first message for naming"
            for item in transcript["messages"]
        )
        with client.websocket_connect("/ws/ws-client") as ws:
            replayed = []
            while True:
                event = ws.receive_json()
                if event["type"] == "history_done":
                    break
                replayed.append(event)
            assert any(
                event.get("type") == "model_message"
                and event.get("content") == "reply: A long first message for naming"
                for event in replayed
            )
    finally:
        cleanup()


def test_switching_keeps_sessions_and_their_volumes_separate(monkeypatch):
    store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        first_chat = client.post("/api/sessions/switch-client/chats").json()["chat"]
        with client.websocket_connect("/ws/switch-client") as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "message", "id": "a1", "content": "work in A"})
            deadline = time.time() + 5
            while time.time() < deadline:
                event = ws.receive_json()
                if event.get("type") == "model_message":
                    break

        second_chat = client.post("/api/sessions/switch-client/chats").json()["chat"]
        first_again = client.post(
            f"/api/sessions/switch-client/chats/{first_chat['id']}/activate"
        )
        assert first_again.status_code == 200
        first_stored = store.get_chat("switch-client", first_chat["id"])
        second_stored = store.get_chat("switch-client", second_chat["id"])
        assert first_stored["workspace_volume"] != second_stored["workspace_volume"]
        assert first_stored["uploads_volume"] != second_stored["uploads_volume"]
        assert store.get_active_chat("switch-client")["chat_id"] == first_chat["id"]

        snapshot = client.get(
            f"/api/sessions/switch-client/chats/{first_chat['id']}"
        ).json()
        assert any(event.get("content") == "work in A" for event in snapshot["history"])
    finally:
        cleanup()


def test_history_survives_a_server_restart_with_a_new_store_connection(monkeypatch):
    old_store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        client.post("/api/sessions/restart-client/chats")
        with client.websocket_connect("/ws/restart-client") as ws:
            ws.receive_json()
            ws.receive_json()
            ws.send_json({"type": "message", "id": "r1", "content": "before restart"})
            while True:
                event = ws.receive_json()
                if event.get("type") in {"model_message", "error"}:
                    break
            assert event["type"] == "model_message", event
        stored_chat = old_store.get_active_chat("restart-client")
        for record in list(server_module._sessions.values()):
            record.teardown()
            record.worker.join(timeout=3)
        server_module._sessions.clear()
        old_store.close()

        new_store = SessionStore(old_store.path)
        monkeypatch.setattr(server_module, "_session_store", new_store)
        restarted = TestClient(server_module.app)
        with restarted.websocket_connect("/ws/restart-client") as ws:
            replayed = []
            while True:
                event = ws.receive_json()
                if event.get("type") == "history_done":
                    break
                replayed.append(event)
            assert any(
                item.get("type") == "model_message"
                and item.get("content") == "reply: before restart"
                for item in replayed
            ), replayed
            assert any(
                item.get("type") == "user_message"
                and item.get("content") == "before restart"
                for item in replayed
            ), replayed
        assert (
            new_store.get_active_chat("restart-client")["chat_id"]
            == stored_chat["chat_id"]
        )
    finally:
        cleanup()


def test_switch_waits_for_a_running_turn_before_creating_the_new_pod(monkeypatch):
    _store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        client.post("/api/sessions/busy-client/chats")
        with client.websocket_connect("/ws/busy-client") as ws:
            ws.receive_json()
            ws.receive_json()
            agent = FakeAgentSession.instances[-1]
            agent.hold_turn.clear()
            agent.turn_started.clear()
            ws.send_json({"type": "message", "id": "busy-1", "content": "hold me"})
            assert agent.turn_started.wait(3.0), "the first turn never started"

            result = {}
            switch_done = threading.Event()

            def do_switch():
                response = client.post("/api/sessions/busy-client/chats")
                result["status"] = response.status_code
                result["body"] = response.json()
                switch_done.set()

            thread = threading.Thread(target=do_switch)
            thread.start()
            time.sleep(0.25)
            assert not switch_done.is_set(), (
                "switching must not finish while the foreground turn is still running"
            )
            assert agent.cancelled is False, (
                "switching must let the running tool finish, not cancel it"
            )
            agent.hold_turn.set()
            assert switch_done.wait(5.0), (
                "the switch did not finish after the turn boundary"
            )
            thread.join(timeout=2.0)
            assert result["status"] == 200, result
            assert result["body"]["active_chat_id"]
            assert agent.cancelled is True
    finally:
        cleanup()


def test_switch_freezes_queued_followups_instead_of_running_them(monkeypatch):
    store, cleanup = _setup(monkeypatch)
    try:
        client = TestClient(server_module.app)
        first = client.post("/api/sessions/freeze-client/chats").json()["chat"]
        with client.websocket_connect("/ws/freeze-client") as ws:
            ws.receive_json()
            ws.receive_json()
            agent = FakeAgentSession.instances[-1]
            agent.hold_turn.clear()
            agent.turn_started.clear()
            ws.send_json({"type": "message", "id": "first", "content": "run"})
            assert agent.turn_started.wait(3.0)
            ws.send_json({"type": "message", "id": "second", "content": "later"})
            time.sleep(0.15)

            switched = {}
            done = threading.Event()

            def do_switch():
                switched["response"] = client.post("/api/sessions/freeze-client/chats")
                done.set()

            thread = threading.Thread(target=do_switch)
            thread.start()
            time.sleep(0.2)
            agent.hold_turn.set()
            assert done.wait(5.0)
            thread.join(timeout=2.0)
            assert switched["response"].status_code == 200

        frozen = store.list_frozen(first["id"])
        assert [(item["id"], item["content"]) for item in frozen] == [
            ("second", "later")
        ]
        assert any(
            event.get("type") == "queued_message_frozen" and event.get("id") == "second"
            for event in store.load_events(first["id"])
        )
    finally:
        cleanup()


def test_websocket_sends_preparing_until_the_pod_is_ready(monkeypatch):
    record = server_module.SessionRecord.__new__(server_module.SessionRecord)
    record.event_log = []
    record.event_log_lock = threading.Lock()
    record.subscribers = []
    record.connected = False
    record.container = None
    record.container_starting = True
    record.busy = threading.Event()
    record.touch = lambda: None
    monkeypatch.setattr(server_module, "get_or_create_session", lambda _cid: record)
    client = TestClient(server_module.app)
    with client.websocket_connect("/ws/preparing-client") as ws:
        assert ws.receive_json() == {"type": "history_done"}
        event = ws.receive_json()
        assert event == {
            "type": "preparing",
            "text": "Preparing execution environment, please wait...",
        }
        record.container_starting = False
        record.push({"type": "ready"}, persistent=False)
        assert ws.receive_json() == {"type": "ready"}


def main():
    run_suite(
        [
            test_http_chat_lifecycle_persists_chat_metadata,
            test_websocket_turn_persists_history_title_and_reconnects,
            test_switching_keeps_sessions_and_their_volumes_separate,
            test_history_survives_a_server_restart_with_a_new_store_connection,
            test_switch_waits_for_a_running_turn_before_creating_the_new_pod,
            test_switch_freezes_queued_followups_instead_of_running_them,
            test_websocket_sends_preparing_until_the_pod_is_ready,
        ]
    )


if __name__ == "__main__":
    main()
