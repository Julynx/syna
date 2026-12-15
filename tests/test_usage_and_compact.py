"""Tests for session usage accounting and the manual /compact command.

The usage event carries the last main-loop request's prompt tokens
(the conversation's context size) and the session's cumulative cost;
summarizer requests accumulate cost silently so the chip never flashes
a non-conversational number. `compact_now` is the manual trigger: it
ignores the enable_compaction switch and the automatic gates, elides
first, and announces when there is nothing to compact.
"""

import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities.tools import TOOL_REGISTRY
from syna.protocol.channel import format_tool_result_content, is_channel_message
from syna.state import register_container, unregister_container


class FakePod:
    """Records nothing; stands in for a bollard Container."""

    def exec(self, argv, **kwargs):
        return ""

    def copy_to(self, host_path: str, pod_dir: str):
        Path(host_path).write_text("persisted", encoding="utf-8")


class FakeMessage:
    def __init__(self, content=None, tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls
        self.refusal = None


class FakeChoice:
    def __init__(self, message):
        self.message = message
        self.finish_reason = (
            "stop" if not getattr(message, "tool_calls", None) else "tool_calls"
        )


class FakeResponse:
    def __init__(self, message, usage=None):
        self.choices = [FakeChoice(message)]
        self.usage = usage


class FakeChat:
    """Queued replies; optionally reports usage with every response."""

    def __init__(self, replies, prompt_tokens=None, cached_tokens=0, cost=None):
        self.replies = list(replies)
        self.requests = []
        self.chat = self
        self.prompt_tokens = prompt_tokens
        self.cached_tokens = cached_tokens
        self.cost = cost

    def send(self, **request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        message = (
            reply
            if isinstance(reply, FakeMessage)
            else FakeMessage(content=reply, tool_calls=None)
        )
        usage = None
        if self.prompt_tokens is not None:
            usage = SimpleNamespace(
                prompt_tokens=self.prompt_tokens,
                prompt_tokens_details=SimpleNamespace(cached_tokens=self.cached_tokens),
                cost=self.cost,
            )
        return FakeResponse(message, usage)


def _make_tool_call_reply(name, args, call_id="call_1"):
    return FakeMessage(
        content=None,
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": _json_args(args)},
            }
        ],
    )


def _json_args(args):
    import json

    return json.dumps(args)


def _make_session(events, **overrides):
    from syna.conversation.session import AgentSession

    session = AgentSession(
        session_id="usage-test",
        on_event=events.append,
    )
    session.dump_path = Path(tempfile.mkdtemp(prefix="syna-usage-")) / "dump.json"
    session.request_delay = 0
    session.context_budget_tokens = 10**9
    session.elide_keep_recent_messages = 0
    session.elide_interval_messages = 10**6
    session.elide_every_requests = 10**6
    for key, value in overrides.items():
        setattr(session, key, value)
    return session


def test_main_loop_emits_usage_events():
    """One usage event per main request, with the cumulative session cost."""
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.client = FakeChat(
            [
                _make_tool_call_reply("smoke_tool", {"label": "x"}),
                FakeMessage(content="done", tool_calls=None),
            ],
            prompt_tokens=1200,
            cached_tokens=300,
            cost=0.01,
        )
        session.run_turn("probe")
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    usage_events = [event for event in events if event.get("type") == "usage"]
    assert len(usage_events) == 2, usage_events
    assert all(event["context_tokens"] == 1200 for event in usage_events)
    assert usage_events[0]["cost"] == 0.01
    assert usage_events[1]["cost"] == 0.02, "the cost must accumulate"
    totals = session._usage_totals
    assert totals["requests"] == 2
    assert totals["cost"] == 0.02


def test_summarizer_requests_accumulate_without_emitting():
    """The compaction request costs money but never reports a context size."""
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.client = FakeChat(
            [
                _make_tool_call_reply(
                    "smoke_tool", {"label": "y" * 2000}, call_id="call_1"
                ),
                FakeMessage(content="done", tool_calls=None),
            ],
            prompt_tokens=1200,
            cached_tokens=0,
            cost=0.01,
        )
        session.run_turn("probe")
        events.clear()
        session.client = FakeChat(
            [FakeMessage(content="the summary", tool_calls=None)],
            prompt_tokens=500,
            cached_tokens=0,
            cost=0.25,
        )
        session.compact_now()
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert not [event for event in events if event.get("type") == "usage"], (
        "the summarizer's prompt size must not reach the usage chip"
    )
    assert session._usage_totals["cost"] == 0.27, "its cost still accumulates"
    assert any(event.get("type") == "compaction" for event in events)
    assert any(
        is_channel_message(message.get("content") or "", "COMPACTION")
        for message in session.messages
    ), "the summary must be spliced into history on the compaction channel"


def test_main_loop_pairs_the_estimate_with_real_usage():
    """The correction is derived from the request the estimate was taken on.

    `_pending_request_estimate` is captured right before the request and
    consumed by the response's usage callback, so the observed ratio is
    the estimator's error for exactly the billed message list.
    """
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.client = FakeChat(
            [
                _make_tool_call_reply("smoke_tool", {"label": "x"}),
                FakeMessage(content="done", tool_calls=None),
            ],
            prompt_tokens=900,
            cached_tokens=0,
            cost=0.001,
        )
        session.run_turn("probe")
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert session._pending_request_estimate is None, "the pairing is consumed"
    assert session._estimate_correction < 1.0, (
        "a 900-token bill against a multi-thousand-token estimate must"
        " pull the correction down"
    )


def test_compaction_resets_the_estimate_correction():
    """The spliced summary is new composition; the old ratio no longer applies."""
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session._estimate_correction = 1.7
        session.client = FakeChat(
            [
                _make_tool_call_reply(
                    "smoke_tool", {"label": "y" * 2000}, call_id="call_1"
                ),
                FakeMessage(content="done", tool_calls=None),
            ]
        )
        session.run_turn("probe")
        session.client = FakeChat([FakeMessage(content="the summary", tool_calls=None)])
        session.compact_now()
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert session._estimate_correction == 1.0, (
        "the correction must reset when compaction rewrites history"
    )


def test_compaction_requests_run_at_low_effort_with_an_extended_timeout(monkeypatch):
    """The summarizer works through a huge transcript at the cheapest effort.

    A high reasoning effort over a near-budget transcript is what made
    compaction slow enough to time out and fail; the summarizer writes
    one summary, so it does not need the main agent's depth. Endpoints
    without an effort field keep the field unset. The request gets twice
    the normal read timeout, because its failure ("continuing with full
    history") leaves the session over budget.
    """
    import syna.conversation.session as session_module

    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    monkeypatch.setattr(session_module, "load_request_timeout_ms", lambda: 200000)

    def run_a_compaction(thinking_effort):
        session = _make_session([])
        session.thinking_effort = thinking_effort
        session.client = FakeChat(
            [
                _make_tool_call_reply(
                    "smoke_tool", {"label": "y" * 2000}, call_id="call_1"
                ),
                FakeMessage(content="done", tool_calls=None),
            ]
        )
        session.run_turn("probe")
        session.client = FakeChat([FakeMessage(content="the summary", tool_calls=None)])
        session.compact_now()
        return session.client.requests[0]

    try:
        request = run_a_compaction("medium")
        assert request["reasoning"] == {"effort": "low"}, (
            "the summarizer must not run at the main agent's effort"
        )
        assert request["timeout_ms"] == 400000, (
            "compaction needs twice the normal read timeout"
        )

        request = run_a_compaction(None)
        assert "reasoning" not in request, (
            "an endpoint without an effort field must not receive one"
        )
        assert request["timeout_ms"] == 400000
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)


def test_manual_compact_elides_with_the_corrected_budget():
    """compact_now uses the corrected token total, like the automatic path.

    The raw estimate sits under the budget while the correction puts it
    over, so the elision inside the manual command must see the budget
    as exceeded and run unconditionally.
    """
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.context_budget_tokens = 5000
        session._estimate_correction = 1.5
        session.messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "x" * 16000},
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": format_tool_result_content(
                    status="ok",
                    output="o" * 2000,
                    saved_to="/tool_outputs/0001_smoke.txt",
                ),
            },
        ]
        session.client = FakeChat([FakeMessage(content="the summary", tool_calls=None)])
        session.compact_now()
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    tool_message = next(
        message
        for message in session.messages
        if is_channel_message(message.get("content") or "", "TOOL_RESULTS")
    )
    assert "output elided" in tool_message["content"], (
        "the corrected total is over budget, so the budget path must elide"
    )


def test_compact_now_without_compactable_announces_nothing():
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.client = FakeChat(
            [_make_tool_call_reply] * 0 + [],  # never consumed
            prompt_tokens=10,
            cached_tokens=0,
            cost=0.0,
        )
        session.compact_now()
    finally:
        unregister_container()

    assert not session.client.requests, "nothing compactable must not ask the model"
    info = [event for event in events if event.get("type") == "info"]
    assert info and info[0]["text"] == "Nothing to compact yet.", info


def test_compact_now_ignores_the_master_switch():
    """The manual command works with enable_compaction turned off."""
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events, compaction_enabled=False)
        session.client = FakeChat(
            [
                _make_tool_call_reply(
                    "smoke_tool", {"label": "y" * 2000}, call_id="call_1"
                ),
                FakeMessage(content="done", tool_calls=None),
            ]
        )
        session.run_turn("probe")
        session.client = FakeChat([FakeMessage(content="the summary", tool_calls=None)])
        session.compact_now()
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert any(event.get("type") == "compaction" for event in events), (
        "a manual compaction must run even with enable_compaction false"
    )


def test_usage_events_carry_the_models_context_window(monkeypatch):
    """The chip's denominator is the model's real window from the fetch."""
    import syna.conversation.session as session_module

    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.model = "test/model"
        session.client = FakeChat(
            [FakeMessage(content="done", tool_calls=None)],
            prompt_tokens=7000,
            cached_tokens=0,
            cost=0.0003,
        )
        monkeypatch.setattr(
            session_module,
            "peek_context_lengths",
            lambda: {"test/model": 1000000},
        )
        session.run_turn("probe")
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    usage_events = [event for event in events if event.get("type") == "usage"]
    assert len(usage_events) == 1, usage_events
    assert usage_events[0]["context_tokens"] == 7000
    assert usage_events[0]["context_window"] == 1000000
    assert usage_events[0]["cost"] == 0.0003


def test_usage_events_omit_an_unknown_window():
    """Without the models fetch there is no denominator to show."""
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    register_container(FakePod())
    try:
        events = []
        session = _make_session(events)
        session.client = FakeChat(
            [FakeMessage(content="done", tool_calls=None)],
            prompt_tokens=7000,
            cached_tokens=0,
            cost=0.0003,
        )
        session.run_turn("probe")
    finally:
        unregister_container()
        TOOL_REGISTRY.pop("smoke_tool", None)

    usage_events = [event for event in events if event.get("type") == "usage"]
    assert usage_events[0]["context_window"] is None


def _make_subagent_session(parent, events):
    """A subagent session wired to forward its spend to its spawner."""
    from syna.conversation.session import AgentSession

    subagent = AgentSession(
        session_id="subagent-usage-test",
        on_event=events.append,
        cost_sink=parent.report_background_cost,
    )
    subagent.dump_path = (
        Path(tempfile.mkdtemp(prefix="syna-subagent-usage-")) / "dump.json"
    )
    subagent.request_delay = 0
    subagent.context_budget_tokens = 10**9
    subagent.elide_keep_recent_messages = 0
    subagent.elide_interval_messages = 10**6
    subagent.elide_every_requests = 10**6
    return subagent


def test_subagent_cost_bubbles_to_the_parent_per_request():
    """A subagent session forwards every request's cost to its spawner.

    The parent's totals grow without a main-loop request of its own, and
    the forwarded event re-sends the parent's last context numbers so
    the chip's gauge survives the cost-only update.
    """
    events = []
    parent = _make_session(events)
    parent.client = FakeChat(
        [FakeMessage(content="hello", tool_calls=None)],
        prompt_tokens=8000,
        cached_tokens=0,
        cost=0.02,
    )
    parent.run_turn("probe")

    subagent = _make_subagent_session(parent, [])
    subagent.client = FakeChat(
        [FakeMessage(content="did the work", tool_calls=None)],
        prompt_tokens=3000,
        cached_tokens=0,
        cost=0.05,
    )
    subagent.run_turn("goal")

    assert parent._usage_totals["cost"] == 0.07, "the spend must bubble up"
    assert subagent._usage_totals["cost"] == 0.05, (
        "the subagent's own totals stay local"
    )
    usage_events = [event for event in events if event.get("type") == "usage"]
    assert len(usage_events) == 2, usage_events
    assert usage_events[0]["cost"] == 0.02
    assert usage_events[1]["cost"] == 0.07
    assert usage_events[1]["context_tokens"] == 8000, (
        "a cost-only update must carry the context the gauge renders"
    )
    assert usage_events[1]["context_window"] is None


def test_forwarded_cost_before_the_first_main_request_skips_the_emit():
    """Without context numbers there is nothing for the chip to rebuild.

    The totals still absorb the cost; the next main-loop event carries
    the whole total, so nothing is lost.
    """
    events = []
    parent = _make_session(events)
    parent.report_background_cost(0.5)
    assert parent._usage_totals["cost"] == 0.5
    assert not [event for event in events if event.get("type") == "usage"]

    parent.client = FakeChat(
        [FakeMessage(content="ok", tool_calls=None)],
        prompt_tokens=100,
        cached_tokens=0,
        cost=0.1,
    )
    parent.run_turn("probe")

    usage_events = [event for event in events if event.get("type") == "usage"]
    assert usage_events[-1]["cost"] == 0.6


def test_nested_spawns_chain_their_cost_through_the_tree():
    """The context sink composes: each level forwards to its spawner.

    A main session's sink is its own reporter; a subagent's is the sink
    its spawn captured, so a nested spawn forwards through the
    intermediate agent and lands in the main session's totals.
    """
    events = []
    main = _make_session(events)
    subagent = _make_subagent_session(main, events)
    nested = _make_subagent_session(subagent, events)
    nested.cost_sink = subagent._context_cost_sink()

    assert main._context_cost_sink() == main.report_background_cost
    assert subagent._context_cost_sink() == main.report_background_cost
    assert nested._context_cost_sink() == main.report_background_cost

    subagent.client = FakeChat(
        [FakeMessage(content="done", tool_calls=None)],
        prompt_tokens=1000,
        cached_tokens=0,
        cost=0.03,
    )
    subagent.run_turn("goal")
    assert main._usage_totals["cost"] == 0.03


def test_background_cost_reports_are_thread_safe():
    """Foreign-thread forwards cannot tear the totals."""
    events = []
    parent = _make_session(events)
    parent.client = FakeChat(
        [FakeMessage(content="ok", tool_calls=None)],
        prompt_tokens=50,
        cached_tokens=0,
        cost=0.0,
    )
    parent.run_turn("probe")

    def report():
        for _ in range(200):
            parent.report_background_cost(0.001)

    threads = [threading.Thread(target=report) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert abs(parent._usage_totals["cost"] - 1.6) < 1e-9


def test_zero_cost_subagent_requests_do_not_forward():
    """A zero-cost request changes nothing a front-end could render.

    Go within its allowance reports cost 0 for every request; forwarding
    it would emit an identical event per subagent request, so falsy
    costs stay local.
    """
    events = []
    parent = _make_session(events)
    parent.client = FakeChat(
        [FakeMessage(content="hello", tool_calls=None)],
        prompt_tokens=8000,
        cached_tokens=0,
        cost=0.02,
    )
    parent.run_turn("probe")

    subagent = _make_subagent_session(parent, [])
    subagent.client = FakeChat(
        [FakeMessage(content="did the work", tool_calls=None)],
        prompt_tokens=3000,
        cached_tokens=0,
        cost=0.0,
    )
    subagent.run_turn("goal")

    assert parent._usage_totals["cost"] == 0.02
    usage_events = [event for event in events if event.get("type") == "usage"]
    assert len(usage_events) == 1, usage_events


def main():
    run_suite(
        [
            test_main_loop_emits_usage_events,
            test_main_loop_pairs_the_estimate_with_real_usage,
            test_summarizer_requests_accumulate_without_emitting,
            test_subagent_cost_bubbles_to_the_parent_per_request,
            test_zero_cost_subagent_requests_do_not_forward,
            test_forwarded_cost_before_the_first_main_request_skips_the_emit,
            test_nested_spawns_chain_their_cost_through_the_tree,
            test_background_cost_reports_are_thread_safe,
            test_compaction_resets_the_estimate_correction,
            test_compaction_requests_run_at_low_effort_with_an_extended_timeout,
            test_manual_compact_elides_with_the_corrected_budget,
            test_compact_now_without_compactable_announces_nothing,
            test_compact_now_ignores_the_master_switch,
            test_usage_events_carry_the_models_context_window,
            test_usage_events_omit_an_unknown_window,
        ]
    )


if __name__ == "__main__":
    main()
