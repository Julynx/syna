"""Tests for stopping an active turn at a chat switch.

The model and container are faked, but the real AgentSession loop and
tool-boundary logic run. These tests must fail if a switch causes a
second model request, cancels a running foreground tool, or emits a
user-visible response after the switch was requested.
"""

import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _runner import run_suite
from test_tool_feedback import FakeChat, _make_tool_call

from syna.conversation.session import AgentSession
from syna.protocol import parse

SWITCH_TOOL = "switch_probe_tool"


def _session(replies):
    events = []
    session = AgentSession(session_id="switch-stop-test", on_event=events.append)
    session.dump_path = Path(tempfile.mkdtemp(prefix="syna-switch-stop-")) / "dump.json"
    session.request_delay = 0
    session.context_budget_tokens = 10**9
    session.client = FakeChat(replies)
    return session, events


def test_switch_stop_lets_the_running_tool_finish_without_another_model_call():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def blocking_tool():
        started.set()
        assert release.wait(5.0)
        finished.set()
        return "tool completed"

    old = parse.TOOL_REGISTRY.get(SWITCH_TOOL)
    parse.TOOL_REGISTRY[SWITCH_TOOL] = blocking_tool
    try:
        session, events = _session(
            [
                _make_tool_call(SWITCH_TOOL, {}),
                "this reply must never be requested",
            ]
        )
        error = {}

        def run():
            try:
                session.run_turn("run the blocking tool")
            except BaseException as exc:
                error["exc"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        assert started.wait(2.0), "the tool never started"
        session.request_switch_stop()
        assert thread.is_alive(), "the running tool must not be cancelled"
        release.set()
        thread.join(timeout=4.0)
        assert not thread.is_alive(), "the turn did not stop after the tool boundary"
        assert "exc" not in error, error
        assert finished.is_set(), "the in-flight tool must be allowed to finish"
        assert len(session.client.requests) == 1, (
            "no model request may follow the switch boundary"
        )
        assert not any(
            event.get("type") == "model_message"
            or (event.get("type") == "status" and event.get("text") == "Interrupted.")
            for event in events
        ), events
        tool_results = [
            message for message in session.messages if message.get("role") == "tool"
        ]
        assert tool_results, "the already-started tool result belongs in history"
        assert any(
            message.get("role") == "user"
            and "stopped at the next tool boundary" in str(message.get("content"))
            for message in session.messages
        ), session.messages
    finally:
        if old is None:
            parse.TOOL_REGISTRY.pop(SWITCH_TOOL, None)
        else:
            parse.TOOL_REGISTRY[SWITCH_TOOL] = old


def test_switch_stop_during_a_model_request_discards_its_tool_call():
    called = []
    old = parse.TOOL_REGISTRY.get(SWITCH_TOOL)
    parse.TOOL_REGISTRY[SWITCH_TOOL] = lambda: called.append("ran") or "ran"
    try:
        session, events = _session([_make_tool_call(SWITCH_TOOL, {})])
        sent = []
        original_send = session.client.send

        def send(**request):
            sent.append(request)
            session.request_switch_stop()
            return original_send(**request)

        session.client.send = send
        session.run_turn("probe")
        assert called == [], (
            "a tool from a response arriving after the switch must not run"
        )
        assert len(sent) == 1, "the already-started model request ran once"
        assert not any(event.get("type") == "model_message" for event in events), events
    finally:
        if old is None:
            parse.TOOL_REGISTRY.pop(SWITCH_TOOL, None)
        else:
            parse.TOOL_REGISTRY[SWITCH_TOOL] = old


def test_persistent_transcript_relinks_rewind_points_on_import():
    session, _events = _session([])
    message = {"role": "user", "content": "original"}
    session.messages.append(message)
    session.rewind_points["m1"] = {
        "message": message,
        "text": "original",
        "snap": {"tree": "a" * 40, "nested": {}},
        "pod": 123,
    }
    state = session.export_state()
    restored, _restored_events = _session([])
    assert restored.import_state(state) is True
    point = restored.rewind_points["m1"]
    assert point["message"] is restored.messages[-1]
    assert point["snap"]["tree"] == "a" * 40
    assert point["pod"] == 123


def main():
    run_suite(
        [
            test_switch_stop_lets_the_running_tool_finish_without_another_model_call,
            test_switch_stop_during_a_model_request_discards_its_tool_call,
            test_persistent_transcript_relinks_rewind_points_on_import,
        ]
    )


if __name__ == "__main__":
    main()
