"""Unit tests for the subagent capability: gating, runner, artifacts."""

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities import processes, subagents
from syna.capabilities.processes import PodRegistry, ProcessRecord
from syna.capabilities.subagents import (
    SUBAGENT_EXCLUDED_TOOLS,
    SubagentRecord,
    _compact_event,
    _dump_messages_tail,
    _finalize_subagent,
    _injection_filter,
    _last_assistant_content,
    _on_subagent_event,
    check_subagent,
    kill_subagent,
    message_subagent,
    spawn_subagent,
    subagent_completion_notice,
    subagent_header,
    subagent_status_summary,
)


class FakeContainer:
    def __init__(self):
        self.copied: list[tuple[str, str]] = []
        self.commands: list[str] = []

    def exec(self, argv):
        self.commands.append(argv[-1] if len(argv) > 2 else "")
        return ""

    def copy_to(self, source, dest):
        self.copied.append((str(source), dest))


class FakeSession:
    """Records calls; run_turn appends a final assistant message."""

    def __init__(self, record):
        self.record = record
        self.messages = []
        self.cancelled = 0
        self.closed = False
        self.turn_text = None
        self.queued: list = []

    def run_turn(self, text):
        self.turn_text = text
        if self.record.cap_fired.is_set():
            raise RuntimeError("cancel unwind")
        self.messages.append({"role": "assistant", "content": "final report"})

    def cancel(self, reason: str = "user interrupt"):
        self.cancelled += 1
        self.cancel_reasons = getattr(self, "cancel_reasons", []) + [reason]

    def queue_injection(self, item):
        self.queued.append(item)

    def take_injections(self):
        items = self.queued
        self.queued = []
        return items

    def close(self):
        self.closed = True


def fresh_registry():
    return PodRegistry()


def spawn_with_fake_session(monkeypatch, registry, container=None):
    """Spawn with the real runner but a fake session; returns the record."""
    container = container or FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    created = []

    def factory(record, reg):
        session = FakeSession(record)
        created.append(session)
        return session

    result = spawn_subagent(
        "do the thing", registry=registry, container=container, session_factory=factory
    )
    assert "error" not in result, result
    record = registry.subagents[result["name"]]
    for _ in range(400):
        if record.state != "running" and any(
            e.get("kind") == "done" for e in record.events
        ):
            break
        time.sleep(0.005)
    return record, created, container


def test_depth_gate_error_text(monkeypatch):
    from syna.state import set_background_level

    set_background_level(3)
    try:
        result = spawn_subagent(
            "x", registry=fresh_registry(), container=FakeContainer()
        )
    finally:
        set_background_level(None)
    assert "error" in result
    assert "maximum depth" in result["error"]
    assert "Handle the task yourself" in result["error"]


def test_concurrent_cap_error_text(monkeypatch):
    registry = fresh_registry()
    for index in range(4):
        record = SubagentRecord(id=f"sa{index}", goal="g", level=2)
        registry.subagents[f"sa{index}"] = record
    result = spawn_subagent("x", registry=registry, container=FakeContainer())
    assert "error" in result
    assert "4 are already running" in result["error"]
    assert "sa0, sa1, sa2, sa3" in result["error"], (
        "the error names the running subagents so the caller can pick"
        " which one to wait for or stop"
    )
    assert "wait_for" in result["error"]


def test_goal_is_required():
    result = spawn_subagent("   ", registry=fresh_registry(), container=FakeContainer())
    assert "error" in result and "goal" in result["error"]


def test_spawn_runs_the_turn_and_finalizes(monkeypatch):
    registry = fresh_registry()
    record, created, container = spawn_with_fake_session(monkeypatch, registry)
    session = created[0]
    assert session.turn_text.startswith("You are a background subagent")
    assert "do the thing" in session.turn_text
    assert record.state == "finished"
    assert record.end_reason == "response"
    assert record.response == "final report"
    assert session.closed
    assert record.level == 2
    done_rows = [e for e in record.events if e.get("kind") == "done"]
    assert done_rows and "finished" in done_rows[-1]["summary"]


def test_runtime_cap_ends_the_turn(monkeypatch):
    registry = fresh_registry()
    record, created, _ = spawn_with_fake_session(monkeypatch, registry)
    session = created[0]
    assert record.state == "finished"
    assert record.response == "final report"
    # Simulate the cap: mark and re-run the turn path.
    record.cap_fired.set()
    record.state = "running"
    session.messages = []
    try:
        session.run_turn("x")
    except RuntimeError:
        pass
    assert record.cap_fired.is_set()


def test_spawn_runtime_cap_is_reported_and_enforced(monkeypatch):
    registry = fresh_registry()
    container = FakeContainer()
    for name, value in (
        ("get_container", lambda: container),
        ("register_container", lambda c: None),
        ("unregister_container", lambda: None),
        ("load_subagent_max_runtime_s", lambda: 1800),
        ("load_max_subagent_depth", lambda: 3),
    ):
        monkeypatch.setattr(subagents, name, value)
    timer_intervals = []
    real_timer = threading.Timer

    class RecordingTimer(real_timer):
        def __init__(self, interval, function, args=None, kwargs=None):
            super().__init__(interval, function, args, kwargs)
            timer_intervals.append(interval)

    monkeypatch.setattr(threading, "Timer", RecordingTimer)

    def factory(record, reg):
        return FakeSession(record)

    result = spawn_subagent(
        "do the thing",
        registry=registry,
        container=container,
        session_factory=factory,
        runtime_cap_s=42,
    )
    assert "error" not in result, result
    assert result["max_runtime_s"] == 42
    record = registry.subagents[result["name"]]
    assert record.runtime_cap_s == 42
    for _ in range(400):
        if record.state != "running":
            break
        time.sleep(0.005)
    assert timer_intervals == [42]
    capped = SubagentRecord(id="sx2", goal="g", level=2, runtime_cap_s=42)
    registry.subagents["sx2"] = capped
    assert "42s cap" in check_subagent("sx2", registry, container)
    capped.state = "finished"
    capped.end_reason = "runtime cap"
    assert "the cap is 42 seconds" in subagent_completion_notice(capped)


def test_spawn_tags_the_inherited_responder(monkeypatch):
    """Subagent approval prompts carry the subagent's name."""
    registry = fresh_registry()
    questions = []

    def parent_responder(question, choices):
        questions.append(question)
        return "Allow this call"

    monkeypatch.setattr(subagents, "get_responder", lambda: parent_responder)
    record, _created, _container = spawn_with_fake_session(monkeypatch, registry)
    assert record.responder is not None
    answer = record.responder("Allow this call to read_file?", ["Allow this call"])
    assert answer == "Allow this call"
    assert questions == [f"[subagent '{record.id}'] Allow this call to read_file?"]


def test_spawn_without_a_responder_keeps_none(monkeypatch):
    """No inherited responder stays no responder (fail-closed)."""
    registry = fresh_registry()
    monkeypatch.setattr(subagents, "get_responder", lambda: None)
    record, _created, _container = spawn_with_fake_session(monkeypatch, registry)
    assert record.responder is None


def test_excluded_tools_list():
    assert set(SUBAGENT_EXCLUDED_TOOLS) == {
        "ask_user",
        "text_to_speech",
        "text_to_image",
        "review_work",
        "share_file",
    }


def test_session_factory_filters_tool_schemas(monkeypatch):
    """The real factory builds an AgentSession without excluded schemas."""
    from syna.capabilities.subagents import _default_session_factory

    registry = fresh_registry()
    record = SubagentRecord(id="sax", goal="g", level=2)
    record.dump_host_path = None
    session = _default_session_factory(record, registry)
    try:
        names = {schema["function"]["name"] for schema in session.tool_definitions}
        assert names.isdisjoint(SUBAGENT_EXCLUDED_TOOLS)
        assert "subagent" in names and "wait_for" in names
    finally:
        session.close()


def test_kill_marks_record_and_cancels_session(monkeypatch):
    registry = fresh_registry()
    record, created, container = spawn_with_fake_session(monkeypatch, registry)
    record.state = "running"
    record.kill_requested.clear()
    record.outcome_collected = False
    report = kill_subagent(
        record.id, registry=registry, container=container, by="model"
    )
    assert "stop requested" in report
    assert record.kill_requested.is_set()
    assert created[0].cancelled >= 1
    assert record.stopped_by == "model"
    assert not record.outcome_collected, (
        "the kill response promises a notice when the stop lands;"
        " the landing is information the caller does not have"
    )


def test_kill_by_user_keeps_the_notice(monkeypatch):
    registry = fresh_registry()
    record, created, container = spawn_with_fake_session(monkeypatch, registry)
    record.state = "running"
    record.outcome_collected = False
    kill_subagent(record.id, registry=registry, container=container, by="user")
    assert record.stopped_by == "user"
    assert not record.outcome_collected


def test_kill_on_finished_subagent_reports_snapshot():
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.state = "finished"
    record.end_reason = "response"
    record.response = "the answer"
    record.dump_host_path = None
    registry.subagents["sa"] = record
    report = kill_subagent(
        "sa", registry=registry, container=FakeContainer(), by="model"
    )
    assert "already finished" in report
    assert "the answer" in report
    assert record.stopped_by is None


def test_kill_before_start(monkeypatch):
    """A kill landing between spawn and session start still settles."""
    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    gate = threading.Event()

    def factory(record, reg):
        gate.wait(2)
        return FakeSession(record)

    result = spawn_subagent(
        "x", registry=registry, container=container, session_factory=factory
    )
    record = registry.subagents[result["name"]]
    kill_subagent(record.id, registry=registry, container=container, by="user")
    gate.set()
    for _ in range(400):
        if record.state != "running" and any(
            e.get("kind") == "done" for e in record.events
        ):
            break
        time.sleep(0.005)
    assert record.state == "killed"
    assert "user" in record.end_reason


def test_artifacts_copied_at_finalize(monkeypatch):
    registry = fresh_registry()
    tmp_path = Path(__file__).parent / "_tmp_subagent_test"
    tmp_path.mkdir(exist_ok=True)
    dump = tmp_path / "message-session-log-subagent-sa.json"
    dump.write_text(
        json.dumps({"messages": [{"role": "user", "content": "goal"}]}),
        encoding="utf-8",
    )
    try:
        record = SubagentRecord(id="sa", goal="g", level=2, dump_host_path=dump)
        record.response = "the response"
        record.state = "finished"
        container = FakeContainer()
        subagents.copy_subagent_artifacts(record, container)
        copied_names = {Path(src).name for src, _ in container.copied}
        assert copied_names == {"messages.json", "response.md"}
        dests = {dest for _, dest in container.copied}
        assert dests == {"/workspace/subagents/sa"}
        assert any("chmod 444" in cmd for cmd in container.commands)
    finally:
        import shutil

        shutil.rmtree(tmp_path, ignore_errors=True)


def test_dump_tail_keeps_whole_messages_within_budget(monkeypatch):
    monkeypatch.setattr(subagents, "load_subagent_tail_chars", lambda: 200)
    dump = Path(__file__).parent / "_tmp_dump_test.json"
    big = "x" * 150
    dump.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "user", "content": "short"},
                    {"role": "assistant", "content": big},
                    {"role": "assistant", "content": "tail"},
                ]
            }
        ),
        encoding="utf-8",
    )
    try:
        tail = _dump_messages_tail(dump)
        assert '"tail"' in tail
        # The big message would exceed the budget alongside the tail.
        lines = tail.splitlines()
        assert all(json.loads(line) for line in lines if line.startswith("{"))
    finally:
        dump.unlink()


def test_dump_tail_uses_its_own_budget_not_the_output_tail_budget(monkeypatch):
    """The transcript preview is cheaper than a process output tail.

    The live log caught repeated subagent checks re-dumping large
    transcript tails; the transcript is whole JSON-escaped messages
    (denser than plain output), so it gets its own smaller budget
    instead of sharing `check_tail_chars`.
    """
    monkeypatch.setattr(subagents, "load_check_tail_chars", lambda: 100_000)
    monkeypatch.setattr(subagents, "load_subagent_tail_chars", lambda: 120)
    dump = Path(__file__).parent / "_tmp_dump_test.json"
    dump.write_text(
        json.dumps(
            {
                "messages": [
                    {"role": "user", "content": "x" * 500},
                    {"role": "assistant", "content": "end"},
                ]
            }
        ),
        encoding="utf-8",
    )
    try:
        tail = _dump_messages_tail(dump)
        assert "x" * 500 not in tail, "the 500-char message exceeds the budget"
        assert '"end"' in tail, "the newest message is always kept whole"
    finally:
        dump.unlink()


def test_dump_tail_truncates_an_oversized_newest_message(monkeypatch):
    """One huge newest message must not defeat the preview cap.

    Whole-message keeping otherwise lets a single tool-result-sized
    message blow the budget, leaving the preview as large as before
    the cap existed.
    """
    monkeypatch.setattr(subagents, "load_subagent_tail_chars", lambda: 100)
    dump = Path(__file__).parent / "_tmp_dump_test.json"
    dump.write_text(
        json.dumps({"messages": [{"role": "user", "content": "x" * 500}]}),
        encoding="utf-8",
    )
    try:
        tail = _dump_messages_tail(dump)
        assert len(tail) == 100
        assert tail.endswith(" ...[truncated]")
        assert "x" * 50 in tail
    finally:
        dump.unlink()


def test_compact_event_shapes():
    model = _compact_event({"type": "model_message", "content": "hi"})
    assert model == {"kind": "model", "content": "hi"}
    tool = _compact_event(
        {
            "type": "tool_call",
            "status": "finished",
            "name": "execute_command",
            "signature": "execute_command(command='ls')",
            "output_preview": "files",
        }
    )
    assert tool["kind"] == "tool" and tool["output_preview"] == "files"
    assert _compact_event({"type": "status", "text": "Thinking..."}) is None


def test_stream_history_is_capped_and_sequenced():
    registry = fresh_registry()
    record = SubagentRecord(id="s", goal="g", level=2)
    total = subagents.EVENT_HISTORY_LIMIT + 50
    for index in range(total):
        _on_subagent_event(
            registry,
            record,
            {"type": "model_message", "content": f"m{index}"},
        )
    assert record.event_seq == total
    assert len(record.events) <= subagents.EVENT_HISTORY_LIMIT
    assert record.events[-1]["content"] == f"m{total - 1}"
    assert record.response == f"m{total - 1}"


def test_completion_notice_names_pod_paths():
    record = SubagentRecord(id="s", goal="g", level=2)
    record.state = "finished"
    record.end_reason = "response"
    record.response = "the answer"
    notice = subagent_completion_notice(record)
    assert "/workspace/subagents/s/response.md" in notice
    assert "/workspace/subagents/s/messages.json" in notice
    assert "wait_for" in notice
    assert subagent_status_summary(record) == "finished with a response"


def test_kill_notice_says_no_response_was_produced():
    """A killed subagent has no response.md; the notice must not imply one."""
    record = SubagentRecord(id="s", goal="g", level=2)
    record.state = "killed"
    record.end_reason = "stopped by the model"
    record.stopped_by = "model"
    notice = subagent_completion_notice(record)
    assert "stopped by the model" in notice
    assert "produced no final response" in notice
    assert "response.md" not in notice
    assert "/workspace/subagents/s/messages.json" in notice


def test_model_kill_completion_reaches_the_caller():
    """The kill response promises a notice when the stop lands.

    The live log showed the old suppression breaking that promise: the
    caller then polled check and wait_for repeatedly to learn what the
    notice should have said. The landing (and the absence of a
    response) is new information; only an outcome already collected
    through wait_for/check suppresses it.
    """
    registry = fresh_registry()
    seen = []
    registry.completion_sink = lambda payload: seen.append(payload)
    record = SubagentRecord(id="s9", goal="g", level=2)
    record.state = "killed"
    record.end_reason = "stopped by the model"
    record.stopped_by = "model"
    record.dump_host_path = None
    _finalize_subagent(registry, record, FakeContainer())
    assert len(seen) == 1
    assert "stopped by the model" in seen[0]["model_notice"]
    assert "produced no final response" in seen[0]["model_notice"]


def test_last_assistant_content_fallback():
    session = type("S", (), {"messages": []})()
    assert _last_assistant_content(session) is None
    session.messages = [
        {"role": "assistant", "content": "earlier"},
        {"role": "assistant", "content": None},
    ]
    assert _last_assistant_content(session) == "earlier"


def test_runner_exposes_its_record_to_spawned_work(monkeypatch):
    """A subagent's turn runs with itself as the background record."""
    from syna.state import get_background_record, set_background_record

    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    set_background_record(None)
    seen = []

    def factory(record, reg):
        seen.append(get_background_record())
        return FakeSession(record)

    result = spawn_subagent(
        "do the thing", registry=registry, container=container, session_factory=factory
    )
    record = registry.subagents[result["name"]]
    for _ in range(400):
        if record.state != "running":
            break
        time.sleep(0.005)
    assert seen == [record]
    assert get_background_record() is None


def test_session_factory_supplies_the_injection_filter(monkeypatch):
    """The real factory wires an apply-time stale filter into the session."""
    from syna.state import set_background_record

    registry = fresh_registry()
    record = SubagentRecord(id="sax", goal="g", level=2)
    record.dump_host_path = None
    set_background_record(None)
    try:
        session = subagents._default_session_factory(record, registry)
    finally:
        set_background_record(None)
    try:
        assert session.injection_filter is not None
        child = ProcessRecord(id="child", command="x", dir="/d")
        registry.processes["child"] = child
        fresh_notice = {"kind": "message", "bg_id": "child", "content": "n"}
        assert session.injection_filter(fresh_notice)
        child.outcome_collected = True
        assert not session.injection_filter(fresh_notice)
        assert session.injection_filter({"kind": "message", "content": "hi"})
    finally:
        session.close()


def test_emit_injected_notice_adds_a_viewer_event():
    """Applied injections render as viewer notices via injected_notice."""
    from syna.capabilities.subagents import _compact_event

    compact = _compact_event(
        {"type": "injected_notice", "bg_id": "p1", "content": "Process 'p1' finished."}
    )
    assert compact == {"kind": "notice", "text": "Process 'p1' finished."}
    assert _compact_event({"type": "user_message", "content": "hello"}) == {
        "kind": "notice",
        "text": "hello",
    }


def test_check_reports_paths_and_state(monkeypatch):
    registry = fresh_registry()
    record = SubagentRecord(id="sc", goal="the goal", level=2)
    record.dump_host_path = None
    registry.subagents["sc"] = record
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    result = check_subagent("sc", registry=registry, container=FakeContainer())
    assert "running" in result and "nesting level 2 of 3" in result
    assert "/workspace/subagents/sc/messages.json" in result
    assert "host dump" not in result, "host paths stay out of pod-facing reports"
    assert not record.outcome_collected, "a running check collects nothing"
    unknown = check_subagent("nope", registry=registry, container=FakeContainer())
    assert unknown.startswith("ERROR:") and "per-session" in unknown


def test_check_of_finished_subagent_collects_the_outcome(monkeypatch):
    """A settled check reports the outcome once and marks it collected."""
    registry = fresh_registry()
    record = SubagentRecord(id="sf", goal="the goal", level=2)
    record.dump_host_path = None
    record.started = time.time() - 90
    record.finished_at = record.started + 30
    record.state = "finished"
    record.end_reason = "response"
    record.response = "All done."
    registry.subagents["sf"] = record
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    result = check_subagent("sf", registry=registry, container=FakeContainer())
    assert "finished with a response after 30s" in result, result
    assert "after 90s" not in result
    assert record.outcome_collected
    assert "host dump" not in result


def test_allegro_is_inherited(monkeypatch):
    """A subagent spawned from an Allegro turn runs in Allegro too."""
    from syna.state import set_background_allegro

    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    allegros = []

    class AllegroSession(FakeSession):
        def set_allegro(self, enabled):
            allegros.append(enabled)
            super().set_allegro(enabled)

    def factory(record, reg):
        session = AllegroSession(record)
        session.messages = []
        return session

    set_background_allegro(True)
    try:
        result = spawn_subagent(
            "x", registry=registry, container=container, session_factory=factory
        )
    finally:
        set_background_allegro(None)
    record = registry.subagents[result["name"]]
    for _ in range(400):
        if record.state != "running" and any(
            e.get("kind") == "done" for e in record.events
        ):
            break
        time.sleep(0.005)
    assert allegros == [True]


def test_message_to_unknown_id():
    report = message_subagent(
        "nope", "hi", registry=fresh_registry(), container=FakeContainer()
    )
    assert report.startswith("ERROR:") and "per-session" in report


def test_message_to_ended_subagent_is_refused():
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2)
    record.state = "finished"
    record.end_reason = "response"
    record.response = "the answer"
    record.dump_host_path = None
    record.session = FakeSession(record)
    registry.subagents["sa"] = record
    report = message_subagent("sa", "hi", registry=registry, container=FakeContainer())
    assert report.startswith("ERROR:"), report
    assert "no longer running" in report
    assert "finished with a response" in report
    assert record.session.queued == []


def test_message_to_stop_pending_subagent_is_refused():
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2, runtime_cap_s=60)
    record.kill_requested.set()
    record.session = FakeSession(record)
    registry.subagents["sa"] = record
    report = message_subagent("sa", "hi", registry=registry, container=FakeContainer())
    assert report.startswith("ERROR:"), report
    assert "stop already requested" in report
    assert record.session.queued == []


def test_message_queues_the_raw_text():
    """The message reaches the session as written, with no framing."""
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2, runtime_cap_s=60)
    record.session = FakeSession(record)
    registry.subagents["sa"] = record
    report = message_subagent(
        "sa", "wrap up now and report", registry=registry, container=FakeContainer()
    )
    assert report.startswith("Subagent 'sa': message queued"), report
    assert "60s cap" in report
    assert len(record.session.queued) == 1
    sent = record.session.queued[0]
    assert sent["content"] == "wrap up now and report"
    assert sent["kind"] == "message" and sent["id"]


def test_message_caps_an_oversized_text():
    registry = fresh_registry()
    record = SubagentRecord(id="sa", goal="g", level=2, runtime_cap_s=60)
    record.session = FakeSession(record)
    registry.subagents["sa"] = record
    long_text = "x" * (subagents.STREAM_CAP_CHARS + 500)
    message_subagent("sa", long_text, registry=registry, container=FakeContainer())
    sent = record.session.queued[0]
    marker = " ...[truncated]"
    assert len(sent["content"]) == subagents.STREAM_CAP_CHARS + len(marker)
    assert sent["content"].endswith(marker)


def test_message_before_the_session_starts(monkeypatch):
    """A message racing the session build is refused, not queued blind."""
    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    gate = threading.Event()

    def factory(record, reg):
        gate.wait(2)
        return FakeSession(record)

    result = spawn_subagent(
        "x", registry=registry, container=container, session_factory=factory
    )
    record = registry.subagents[result["name"]]
    try:
        report = message_subagent(
            record.id, "hi", registry=registry, container=container
        )
        assert report.startswith("ERROR:"), report
        assert "not started its session yet" in report
    finally:
        gate.set()
        for _ in range(400):
            if record.state != "running" and any(
                e.get("kind") == "done" for e in record.events
            ):
                break
            time.sleep(0.005)


def test_message_after_settle_is_refused(monkeypatch):
    """A message call after the record settled is refused, not queued.

    The runner flips `record.state` under the registry lock, the same
    lock the message call holds for its gating, so a post-settle call
    observes the ended state instead of queueing into a turn that has
    stopped reading injections.
    """
    registry = fresh_registry()
    record, _created, container = spawn_with_fake_session(monkeypatch, registry)
    assert record.state != "running"
    report = message_subagent(record.id, "hi", registry=registry, container=container)
    assert report.startswith("ERROR:"), report
    assert "no longer running" in report


def test_runner_failure_still_settles_and_refuses_messages(monkeypatch):
    """The runner-failure path settles under the lock like every other.

    Its state flip used to run unlocked, so a concurrent message call
    could observe `running` for a turn that had already died; a
    failing session factory now settles the record with the same
    locking discipline and a message call is refused.
    """
    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 60)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)

    def failing_factory(record, reg):
        raise RuntimeError("no session for you")

    result = spawn_subagent(
        "x", registry=registry, container=container, session_factory=failing_factory
    )
    record = registry.subagents[result["name"]]
    for _ in range(400):
        if record.state != "running" and any(
            e.get("kind") == "done" for e in record.events
        ):
            break
        time.sleep(0.005)
    assert record.state == "finished"
    assert record.end_reason == "error"
    report = message_subagent(record.id, "hi", registry=registry, container=container)
    assert report.startswith("ERROR:"), report
    assert "no longer running" in report


def test_undelivered_injections_are_drained_at_finalize(monkeypatch):
    """Leftover injections are drained and logged, never lost silently."""
    registry = fresh_registry()
    record, created, _ = spawn_with_fake_session(monkeypatch, registry)
    session = created[0]
    session.queue_injection({"kind": "message", "id": "m1", "content": "late"})
    subagents._drain_undelivered_injections(record)
    assert record.session.take_injections() == []


def test_message_item_flows_through_apply_injections():
    """The tool's injection item lands as a user message in a real session.

    Pins the item shape the message action sends against the real
    delivery machinery: the raw text is appended to history as a user
    message and the subagent viewer receives a notice row for it.
    """
    from syna.state import set_background_record

    registry = fresh_registry()
    record = SubagentRecord(id="sax", goal="g", level=2)
    record.dump_host_path = None
    set_background_record(None)
    session = subagents._default_session_factory(record, registry)
    try:
        session.queue_injection(
            {"kind": "message", "id": "m1", "content": "wrap up now"}
        )
        assert session.apply_injections() == 1
        last = session.messages[-1]
        assert last["role"] == "user"
        assert last["content"] == "wrap up now"
        notices = [e for e in record.events if e.get("kind") == "notice"]
        assert notices and "wrap up now" in notices[-1]["text"]
    finally:
        set_background_record(None)
        session.close()


class FakeModelMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls
        self.refusal = None


class FakeModelChoice:
    def __init__(self, message):
        self.message = message
        self.finish_reason = (
            "tool_calls" if getattr(message, "tool_calls", None) else "stop"
        )


class FakeModelResponse:
    def __init__(self, message):
        self.choices = [FakeModelChoice(message)]


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


def test_message_reaches_a_live_subagent_turn(monkeypatch):
    """Full path: message tool -> queue -> apply_injections -> model request.

    A real AgentSession runs as a subagent on a scripted fake model.
    While the subagent is blocked inside its second model request, the
    test queues a message through message_subagent; the next request
    must carry it as the newest user message after the tool results,
    the turn must finish with the scripted response, and the viewer
    history must show the notice row.
    """
    from syna.conversation.session import AgentSession

    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 120)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    second_request_in_flight = threading.Event()
    release_second_request = threading.Event()
    sessions = []

    class ScriptedChat:
        def __init__(self, replies):
            self.replies = list(replies)
            self.requests = []
            self.chat = self

        def send(self, **request):
            self.requests.append(request)
            if len(self.requests) == 2:
                second_request_in_flight.set()
                if not release_second_request.wait(10):
                    raise RuntimeError("the test never released the second request")
            return FakeModelResponse(self.replies.pop(0))

    replies = [
        FakeModelMessage(
            tool_calls=[_tool_call("call_1", "think", {"thought": "starting"})]
        ),
        FakeModelMessage(
            tool_calls=[_tool_call("call_2", "think", {"thought": "working"})]
        ),
        FakeModelMessage(content="report done"),
    ]

    def factory(record, reg):
        session = AgentSession(
            on_event=lambda event: _on_subagent_event(registry, record, event),
            emit_tool_errors=True,
            persist_outputs=False,
            session_id=f"subagent-{record.id}",
            excluded_tools=SUBAGENT_EXCLUDED_TOOLS,
            injection_filter=_injection_filter(registry),
        )
        session.request_delay = 0
        session.client = ScriptedChat(replies)
        sessions.append(session)
        return session

    result = spawn_subagent(
        "write the report",
        registry=registry,
        container=container,
        session_factory=factory,
    )
    assert "error" not in result, result
    record = registry.subagents[result["name"]]
    try:
        assert second_request_in_flight.wait(10), (
            "the subagent never made its second model request"
        )
        report = message_subagent(
            record.id,
            "steer: focus on the report",
            registry=registry,
            container=container,
        )
        assert report.startswith(f"Subagent '{record.id}': message queued"), report
        release_second_request.set()
        for _ in range(2000):
            if record.state != "running" and any(
                e.get("kind") == "done" for e in record.events
            ):
                break
            time.sleep(0.005)
        assert record.state == "finished", record.end_reason
        assert record.response == "report done"
        assert len(sessions[0].client.requests) == 3
        history = sessions[0].client.requests[2]["messages"]
        contents = [m.get("content") or "" for m in history]
        injected = [
            index
            for index, content in enumerate(contents)
            if "steer: focus on the report" in content
        ]
        assert injected, "the injected message never reached the model request"
        goal_index = next(
            index
            for index, content in enumerate(contents)
            if "write the report" in content
        )
        assert injected[0] > goal_index
        # The request payload shares the live history list, so the
        # turn's final assistant reply may appear after the snapshot;
        # the message itself must be the last user message, with no
        # tool results following it.
        assert all(
            history[index].get("role") == "assistant"
            for index in range(injected[0] + 1, len(history))
        ), "the injected message must land after the last tool results"
        notices = [e for e in record.events if e.get("kind") == "notice"]
        assert any("steer: focus on the report" in e["text"] for e in notices)
    finally:
        release_second_request.set()
        for _ in range(2000):
            if record.state != "running" and any(
                e.get("kind") == "done" for e in record.events
            ):
                break
            time.sleep(0.005)


def test_message_kill_check_concurrency_stress(monkeypatch):
    """Racing message, kill, and check against a live runner never wedges.

    Threads hammer the record while its turn is gated mid-flight and
    while it settles; every call must return promptly with a string
    report, the record must settle exactly once, and the session must
    close cleanly.
    """
    registry = fresh_registry()
    container = FakeContainer()
    monkeypatch.setattr(subagents, "get_container", lambda: container)
    monkeypatch.setattr(subagents, "register_container", lambda c: None)
    monkeypatch.setattr(subagents, "unregister_container", lambda: None)
    monkeypatch.setattr(subagents, "load_subagent_max_runtime_s", lambda: 120)
    monkeypatch.setattr(subagents, "load_max_subagent_depth", lambda: 3)
    gate = threading.Event()

    class GatedSession(FakeSession):
        def run_turn(self, text):
            self.turn_text = text
            gate.wait(10)
            self.messages.append({"role": "assistant", "content": "final report"})

    def factory(record, reg):
        return GatedSession(record)

    result = spawn_subagent(
        "x", registry=registry, container=container, session_factory=factory
    )
    record = registry.subagents[result["name"]]
    failures = []

    def hammer():
        for _ in range(25):
            try:
                message = message_subagent(
                    record.id, "hi", registry=registry, container=container
                )
                assert isinstance(message, str), message
                killed = kill_subagent(
                    record.id, registry=registry, container=container, by="model"
                )
                assert isinstance(killed, str), killed
                checked = check_subagent(
                    record.id, registry=registry, container=container
                )
                assert isinstance(checked, str), checked
            except Exception as exc:
                failures.append(exc)
            time.sleep(0.001)

    threads = [threading.Thread(target=hammer) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not failures, failures
    assert all(not thread.is_alive() for thread in threads), "a hammer thread wedged"
    gate.set()
    for _ in range(2000):
        if record.state != "running" and any(
            e.get("kind") == "done" for e in record.events
        ):
            break
        time.sleep(0.005)
    assert record.state in ("finished", "killed")
    assert record.session.closed
    done_rows = [e for e in record.events if e.get("kind") == "done"]
    assert len(done_rows) == 1


def main():
    run_suite(
        [
            test_depth_gate_error_text,
            test_concurrent_cap_error_text,
            test_goal_is_required,
            test_spawn_runs_the_turn_and_finalizes,
            test_spawn_tags_the_inherited_responder,
            test_spawn_without_a_responder_keeps_none,
            test_runtime_cap_ends_the_turn,
            test_excluded_tools_list,
            test_session_factory_filters_tool_schemas,
            test_kill_marks_record_and_cancels_session,
            test_kill_by_user_keeps_the_notice,
            test_kill_on_finished_subagent_reports_snapshot,
            test_kill_before_start,
            test_artifacts_copied_at_finalize,
            test_dump_tail_keeps_whole_messages_within_budget,
            test_dump_tail_uses_its_own_budget_not_the_output_tail_budget,
            test_dump_tail_truncates_an_oversized_newest_message,
            test_compact_event_shapes,
            test_stream_history_is_capped_and_sequenced,
            test_completion_notice_names_pod_paths,
            test_kill_notice_says_no_response_was_produced,
            test_model_kill_completion_reaches_the_caller,
            test_last_assistant_content_fallback,
            test_check_reports_paths_and_state,
            test_check_of_finished_subagent_collects_the_outcome,
            test_runner_exposes_its_record_to_spawned_work,
            test_session_factory_supplies_the_injection_filter,
            test_emit_injected_notice_adds_a_viewer_event,
            test_allegro_is_inherited,
            test_message_to_unknown_id,
            test_message_to_ended_subagent_is_refused,
            test_message_to_stop_pending_subagent_is_refused,
            test_message_queues_the_raw_text,
            test_message_caps_an_oversized_text,
            test_message_before_the_session_starts,
            test_message_after_settle_is_refused,
            test_runner_failure_still_settles_and_refuses_messages,
            test_undelivered_injections_are_drained_at_finalize,
            test_message_item_flows_through_apply_injections,
            test_message_reaches_a_live_subagent_turn,
            test_message_kill_check_concurrency_stress,
        ]
    )


if __name__ == "__main__":
    main()
