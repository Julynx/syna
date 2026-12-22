"""Tests for the harness's terminal timeout semantics.

A worker thread exists to enforce a call's deadline, not to let the
conversation move on while work continues. At the deadline the harness
sets the call's cancel event and waits up to the stop grace: a worker
that exits within the grace delivers its real outcome (a ToolCancelled
exception becomes the deadline notice), and a worker that ignores the
stop request is detached with the hung-call notice.
"""

import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import MonkeyPatch, run_suite

from syna.protocol import parse
from syna.state import ToolCancelled, get_cancel_event

SLOW_TOOL = "slow_stub_tool"


def _register_tool(monkeypatch: MonkeyPatch, fn):
    monkeypatch.setitem(parse.TOOL_REGISTRY, SLOW_TOOL, fn)


def test_call_finishing_before_deadline_returns_normally(monkeypatch):
    _register_tool(monkeypatch, lambda: "done")
    output, timed_out, exit_code, _file_fingerprint = parse.execute_tool_with_timeout(
        SLOW_TOOL, {}, 5.0
    )
    assert output == "done"
    assert not timed_out
    assert exit_code is None


def test_error_from_the_tool_propagates(monkeypatch):
    def failing():
        raise ValueError("boom")

    _register_tool(monkeypatch, failing)
    try:
        parse.execute_tool_with_timeout(SLOW_TOOL, {}, 5.0)
    except ValueError as exc:
        assert "boom" in str(exc)
    else:
        raise AssertionError("the tool's exception must propagate")


def test_error_row_keeps_the_tool_recorded_exit_code(monkeypatch):
    """A tool that set an exit code before raising keeps it on the row."""

    def failing_after_exit_code():
        from syna.state import set_last_exit_code

        set_last_exit_code(7)
        raise ValueError("boom after exit code")

    _register_tool(monkeypatch, failing_after_exit_code)
    outcome = parse.parse_and_execute_tools(
        [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": SLOW_TOOL, "arguments": "{}"},
            }
        ],
        echo_errors=False,
        tool_timeout_s=5.0,
    )
    row = outcome.outputs[0]
    assert row["status"] == "error", row
    assert row["exit_code"] == 7, row


def test_cancel_event_reaches_the_worker(monkeypatch):
    seen = {}

    def observing():
        seen["event"] = get_cancel_event()
        return "done"

    _register_tool(monkeypatch, observing)
    parse.execute_tool_with_timeout(SLOW_TOOL, {}, 5.0)
    assert seen["event"] is not None, "the worker must see the cancel event"


def test_toolcancelled_becomes_the_deadline_notice(monkeypatch):
    def stopping():
        event = get_cancel_event()
        assert event is not None
        if not event.wait(2.0):
            raise AssertionError("the cancel event never fired")
        raise ToolCancelled("stopped")

    _register_tool(monkeypatch, stopping)
    output, timed_out, _exit_code, _file_fingerprint = parse.execute_tool_with_timeout(
        SLOW_TOOL, {}, 0.1
    )
    assert timed_out
    assert "stopped after 0.1 seconds" in output, output
    assert "nothing is running in the background" in output, output


def test_grace_completion_delivers_the_real_result(monkeypatch):
    """A call that finishes just past the deadline delivers its result.

    The deadline starts the stop; if the work completes anyway within
    the grace, the result is real and must not be discarded.
    """
    monkeypatch.setattr(parse, "load_max_cancel_wait_s", lambda: 5.0)
    started = threading.Event()

    def late_finisher():
        started.set()
        time.sleep(0.3)
        return "late but done"

    _register_tool(monkeypatch, late_finisher)
    output, timed_out, _exit_code, _file_fingerprint = parse.execute_tool_with_timeout(
        SLOW_TOOL, {}, 0.1
    )
    assert output == "late but done"
    assert not timed_out


def test_worker_ignoring_stop_is_detached_with_the_hung_notice(monkeypatch):
    monkeypatch.setattr(parse, "load_max_cancel_wait_s", lambda: 0.05)
    release = threading.Event()
    done = threading.Event()

    def hung():
        release.wait(5.0)
        done.set()
        return "lost result"

    _register_tool(monkeypatch, hung)
    output, timed_out, _exit_code, _file_fingerprint = parse.execute_tool_with_timeout(
        SLOW_TOOL, {}, 0.1
    )
    assert timed_out
    assert "hung" in output, output
    assert "may still be running" in output, output
    assert not done.is_set(), "the worker must still be running right after the detach"
    release.set()
    assert done.wait(2.0), "the detached worker eventually finishes"


def test_untimed_call_waits_for_completion(monkeypatch):
    _register_tool(monkeypatch, lambda: time.sleep(0.3) or "finally")
    output, timed_out, _exit_code, _file_fingerprint = parse.execute_tool_with_timeout(
        SLOW_TOOL, {}, None
    )
    assert output == "finally"
    assert not timed_out


def test_parse_reports_a_hung_call_as_timeout(monkeypatch):
    """The batch pipeline maps a hung call to a failed timeout row."""

    def hung():
        time.sleep(0.5)
        return "lost result"

    _register_tool(monkeypatch, hung)
    monkeypatch.setattr(parse, "load_max_cancel_wait_s", lambda: 0.05)
    outcome = parse.parse_and_execute_tools(
        [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": SLOW_TOOL, "arguments": "{}"},
            }
        ],
        echo_errors=False,
        tool_timeout_s=0.1,
    )
    row = outcome.outputs[0]
    assert row["status"] == "timeout"
    assert "hung" in row["output"], row["output"]


def test_parse_reports_a_stopped_call_as_timeout(monkeypatch):
    """A ToolCancelled call renders as the deadline notice, not an error."""

    def stopping():
        event = get_cancel_event()
        assert event is not None
        assert event.wait(2.0), "the cancel event never fired"
        raise ToolCancelled("stopped")

    _register_tool(monkeypatch, stopping)
    outcome = parse.parse_and_execute_tools(
        [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": SLOW_TOOL, "arguments": "{}"},
            }
        ],
        echo_errors=False,
        tool_timeout_s=0.1,
    )
    row = outcome.outputs[0]
    assert row["status"] == "timeout"
    assert "nothing is running in the background" in row["output"], row["output"]


def test_turn_cancel_stops_a_cooperative_tool_within_grace(monkeypatch):
    from syna.capabilities.verification import (
        pop_turn_cancel_event,
        set_turn_cancel_event,
    )

    turn_cancel = threading.Event()
    started = threading.Event()
    worker_stopped = threading.Event()

    def cooperative():
        event = get_cancel_event()
        assert event is not None
        started.set()
        if event.wait(2.0):
            worker_stopped.set()
            raise ToolCancelled("stopped")
        return "too late"

    _register_tool(monkeypatch, cooperative)
    set_turn_cancel_event(turn_cancel)
    timer = threading.Timer(0.05, turn_cancel.set)
    timer.start()
    began = time.monotonic()
    try:
        try:
            parse.execute_tool_with_timeout(SLOW_TOOL, {}, 30.0)
        except ToolCancelled:
            pass
        else:
            raise AssertionError("turn cancellation must raise ToolCancelled")
    finally:
        timer.cancel()
        pop_turn_cancel_event()
    assert started.is_set()
    assert worker_stopped.wait(1.0), "the tool's own cancel event must fire"
    assert time.monotonic() - began < 2.0, "stop must not wait for the 30s deadline"


def test_turn_cancel_detaches_a_hung_tool_after_the_grace(monkeypatch):
    from syna.capabilities.verification import (
        pop_turn_cancel_event,
        set_turn_cancel_event,
    )

    monkeypatch.setattr(parse, "load_max_cancel_wait_s", lambda: 0.05)
    release = threading.Event()
    done = threading.Event()
    turn_cancel = threading.Event()

    def hung():
        release.wait(5.0)
        done.set()
        return "lost result"

    _register_tool(monkeypatch, hung)
    set_turn_cancel_event(turn_cancel)
    timer = threading.Timer(0.05, turn_cancel.set)
    timer.start()
    began = time.monotonic()
    try:
        try:
            parse.execute_tool_with_timeout(SLOW_TOOL, {}, 30.0)
        except ToolCancelled:
            pass
        else:
            raise AssertionError("a detached hung tool still cancels the turn")
    finally:
        timer.cancel()
        pop_turn_cancel_event()
    assert time.monotonic() - began < 2.0
    assert not done.is_set(), "the hung worker is detached, not waited on"
    release.set()
    assert done.wait(2.0)


def test_parse_propagates_turn_cancel_instead_of_swallowing_it(monkeypatch):
    from syna.capabilities.verification import (
        pop_turn_cancel_event,
        set_turn_cancel_event,
    )

    turn_cancel = threading.Event()
    started = threading.Event()

    def cooperative():
        event = get_cancel_event()
        assert event is not None
        started.set()
        if event.wait(2.0):
            raise ToolCancelled("stopped")
        return "too late"

    _register_tool(monkeypatch, cooperative)
    set_turn_cancel_event(turn_cancel)
    timer = threading.Timer(0.05, turn_cancel.set)
    timer.start()
    try:
        try:
            parse.parse_and_execute_tools(
                [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": SLOW_TOOL, "arguments": "{}"},
                    }
                ],
                echo_errors=False,
                tool_timeout_s=30.0,
            )
        except ToolCancelled:
            pass
        else:
            raise AssertionError("parse must surface turn cancellation")
    finally:
        timer.cancel()
        pop_turn_cancel_event()
    assert started.is_set()


def test_session_stop_cancels_a_running_tool_and_ends_the_turn(monkeypatch):
    from test_tool_feedback import FakeChat, _make_tool_call

    from syna.conversation.session import AgentSession

    started = threading.Event()
    worker_stopped = threading.Event()

    def cancellable():
        event = get_cancel_event()
        assert event is not None
        started.set()
        if event.wait(5.0):
            worker_stopped.set()
            raise ToolCancelled("stopped")
        return "too late"

    _register_tool(monkeypatch, cancellable)
    events = []
    session = AgentSession(session_id="cancel-tool-test", on_event=events.append)
    session.dump_path = Path(tempfile.mkdtemp(prefix="syna-cancel-tool-")) / "dump.json"
    session.request_delay = 0
    session.context_budget_tokens = 10**9
    session.client = FakeChat([_make_tool_call(SLOW_TOOL, {}), "should not be asked"])
    result = {}

    def run():
        result["began"] = time.monotonic()
        session.run_turn("probe")
        result["elapsed"] = time.monotonic() - result["began"]

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(2.0), "the tool never started"
    session.cancel("user interrupt")
    thread.join(timeout=3.0)
    assert not thread.is_alive(), "stop must end the turn while the tool runs"
    assert worker_stopped.wait(1.0), "the tool's cancel event must fire"
    assert len(session.client.requests) == 1, "no model request after the stop"
    assert any(
        event.get("type") == "status" and event.get("text") == "Interrupted."
        for event in events
    ), events


def test_call_deadline_composition(monkeypatch: MonkeyPatch):
    """The per-tool deadline dispatch: regular, untimed, and self-timed."""
    from syna.capabilities import web_search

    assert parse.call_deadline_s("execute_command", 60.0) == 60.0
    assert parse.call_deadline_s("ask_user", 60.0) is None
    assert parse.call_deadline_s("review_work", 60.0) is None
    assert parse.call_deadline_s("web_search", 60.0) == web_search.search_deadline_s()
    monkeypatch.setattr(web_search, "load_web_search_timeout_s", lambda: 10.0)
    monkeypatch.setattr(web_search, "load_browser_launch_timeout_s", lambda: 20.0)
    monkeypatch.setattr(web_search, "load_max_cancel_wait_s", lambda: 1.0)
    assert web_search._search_lock_wait_s() == 91.0, (
        "launch budget + search budget + slack + stop grace"
    )
    assert web_search.search_deadline_s() == 161.0, (
        "the lock wait cap plus the searcher's own budget and slack"
    )


def test_stop_during_a_stalled_model_request_ends_the_turn(monkeypatch: MonkeyPatch):
    """Stop pressed mid-request unwinds at the retry boundary.

    The stalled request's transport error would otherwise be retried on
    a schedule the cancel event cannot interrupt; the wiring hands the
    session's event to ask_question so a set event raises TurnCancelled
    at the retry boundary and the turn ends as interrupted immediately.
    """
    import httpx

    from syna.conversation.session import AgentSession

    events = []
    session = AgentSession(session_id="cancel-test", on_event=events.append)
    session.dump_path = Path(tempfile.mkdtemp(prefix="syna-cancel-")) / "dump.json"
    session.request_delay = 0
    session.context_budget_tokens = 10**9
    cancel_event = session._cancel_event

    class StalledChat:
        def __init__(self):
            self.chat = self
            self.sends = 0

        def send(self, **request):
            self.sends += 1
            cancel_event.set()
            raise httpx.ReadTimeout("The read operation timed out")

    session.client = StalledChat()
    session.run_turn("probe")

    assert session.client.sends == 1, (
        "no retry is sent once the user's stop is observed"
    )
    assert any(
        event.get("type") == "status" and event.get("text") == "Interrupted."
        for event in events
    ), events


def main():
    """Run every cancellation test and report a summary."""
    run_suite(
        [
            test_call_finishing_before_deadline_returns_normally,
            test_error_from_the_tool_propagates,
            test_error_row_keeps_the_tool_recorded_exit_code,
            test_cancel_event_reaches_the_worker,
            test_toolcancelled_becomes_the_deadline_notice,
            test_grace_completion_delivers_the_real_result,
            test_worker_ignoring_stop_is_detached_with_the_hung_notice,
            test_untimed_call_waits_for_completion,
            test_turn_cancel_stops_a_cooperative_tool_within_grace,
            test_turn_cancel_detaches_a_hung_tool_after_the_grace,
            test_parse_propagates_turn_cancel_instead_of_swallowing_it,
            test_session_stop_cancels_a_running_tool_and_ends_the_turn,
            test_call_deadline_composition,
            test_parse_reports_a_hung_call_as_timeout,
            test_parse_reports_a_stopped_call_as_timeout,
            test_stop_during_a_stalled_model_request_ends_the_turn,
        ]
    )


if __name__ == "__main__":
    main()
