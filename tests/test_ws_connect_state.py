"""The WebSocket connect path must settle the client's turn state.

The persisted event log ends on the last persistent event, which is
often a "Thinking..." status notice: busy/ready are pushed
non-persistent by design, so a reloaded page would otherwise show the
stale pill forever. After history_done the server sends one live
busy/ready event reflecting the worker's actual turn state.
"""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite
from fastapi.testclient import TestClient

from syna import server as server_module
from syna.server import SessionRecord


def _make_ws_record():
    """A SessionRecord shell with just the connect path's needs."""
    record = SessionRecord.__new__(SessionRecord)
    record.event_log = []
    record.event_log_lock = threading.Lock()
    record.subscribers = []
    record.connected = False
    record.container = None
    record.container_starting = False
    record.busy = threading.Event()
    record.touch = lambda: None
    return record


def test_connect_sends_ready_after_history_when_idle(monkeypatch):
    monkeypatch.setattr(server_module, "AUTH_TOKEN", "secret123")
    record = _make_ws_record()
    monkeypatch.setattr(server_module, "get_or_create_session", lambda cid: record)
    client = TestClient(server_module.app)

    record.push({"type": "status", "text": "Thinking..."})
    with client.websocket_connect("/ws/wstest?token=secret123") as ws:
        assert ws.receive_json() == {"type": "status", "text": "Thinking..."}
        assert ws.receive_json() == {"type": "history_done"}
        assert ws.receive_json() == {"type": "ready"}
    print("PASS an idle reconnect clears the stale Thinking pill")


def test_connect_sends_busy_when_a_turn_is_running(monkeypatch):
    monkeypatch.setattr(server_module, "AUTH_TOKEN", "secret123")
    record = _make_ws_record()
    monkeypatch.setattr(server_module, "get_or_create_session", lambda cid: record)
    client = TestClient(server_module.app)

    record.push({"type": "status", "text": "Thinking..."})
    record.busy.set()
    try:
        with client.websocket_connect("/ws/wstest?token=secret123") as ws:
            assert ws.receive_json() == {"type": "status", "text": "Thinking..."}
            assert ws.receive_json() == {"type": "history_done"}
            assert ws.receive_json() == {"type": "busy"}
    finally:
        record.busy.clear()
    print("PASS a mid-turn reconnect keeps the working pill")


def _make_list_record(monkeypatch, registry):
    """A SessionRecord shell whose background registry is the given one."""
    record = SessionRecord.__new__(SessionRecord)
    record.container = object()
    record.container_starting = False
    record.touch = lambda: None
    record.background_registry = lambda: registry
    monkeypatch.setattr(server_module, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server_module, "_sessions", {"wstest": record})
    return record


def test_background_list_runtime_s_is_only_reported_when_known(monkeypatch):
    """runtime_s rides only on records whose end time is actually known.

    A finished record reports its true runtime; a killed process whose
    exit has not landed yet (state flipped, finished_at still None)
    reports None, so the card keeps the live elapsed time instead of
    the growing since-spawn number the old state-gated version showed.
    """
    import time as time_module

    from syna.capabilities.processes import PodRegistry, ProcessRecord
    from syna.capabilities.subagents import SubagentRecord

    registry = PodRegistry()
    now = time_module.time()
    finished_proc = ProcessRecord(id="p1", command="sleep", dir="/d")
    finished_proc.state = "exited"
    finished_proc.started = now - 90
    finished_proc.started_at = now - 90
    finished_proc.finished_at = now - 60
    registry.processes["p1"] = finished_proc
    dying_proc = ProcessRecord(id="p2", command="sleep", dir="/d")
    dying_proc.state = "killed"
    dying_proc.started = now - 90
    registry.processes["p2"] = dying_proc
    finished_sub = SubagentRecord(id="s1", goal="g", level=2)
    finished_sub.state = "finished"
    finished_sub.started = now - 90
    finished_sub.finished_at = now - 45
    registry.subagents["s1"] = finished_sub
    running_sub = SubagentRecord(id="s2", goal="g", level=2)
    running_sub.started = now - 10
    registry.subagents["s2"] = running_sub
    _make_list_record(monkeypatch, registry)
    client = TestClient(server_module.app)

    rows = client.get(
        "/api/background/wstest/list",
        headers={"Host": "127.0.0.1:8000", "X-Syna-Token": "secret123"},
    ).json()
    process_rows = {row["name"]: row for row in rows["processes"]}
    subagent_rows = {row["name"]: row for row in rows["subagents"]}
    assert process_rows["p1"]["runtime_s"] is not None
    assert abs(process_rows["p1"]["runtime_s"] - 30.0) < 1.0
    assert process_rows["p2"]["runtime_s"] is None, (
        "a killed process with no end stamp must not report a runtime"
    )
    assert subagent_rows["s1"]["runtime_s"] is not None
    assert abs(subagent_rows["s1"]["runtime_s"] - 45.0) < 1.0
    assert subagent_rows["s2"]["runtime_s"] is None
    print("PASS the background list reports runtime only when the end is known")


def main():
    run_suite(
        [
            test_connect_sends_ready_after_history_when_idle,
            test_connect_sends_busy_when_a_turn_is_running,
            test_background_list_runtime_s_is_only_reported_when_known,
        ]
    )


if __name__ == "__main__":
    main()
