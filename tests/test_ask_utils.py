"""Offline tests for ask_utils reply bookkeeping and the wire payload.

Covers the `_capped` marker (replies cut off by the output-token limit),
the request-side message allowlist that keeps harness bookkeeping off
the wire, the transport-error retry, and the per-request timeout
override.
"""

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx

from _runner import run_suite

from syna import ask_utils


def _fake_client(finish_reason="stop", completion_tokens=10):
    captured = []

    class FakeChat:
        def send(self, **request):
            captured.append(request)
            message = SimpleNamespace(content="done", refusal=None, tool_calls=None)
            choice = SimpleNamespace(finish_reason=finish_reason, message=message)
            usage = SimpleNamespace(completion_tokens=completion_tokens)
            return SimpleNamespace(choices=[choice], usage=usage)

    return SimpleNamespace(chat=FakeChat()), captured


def _ask(monkeypatch, client):
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    with tempfile.TemporaryDirectory() as temp_dir:
        return ask_utils.ask_question(
            client,
            "test/model",
            [{"role": "user", "content": "hi"}],
            delay=0,
            dump_path=Path(temp_dir) / "dump.json",
        )


def test_capped_marker_on_length_finish_reason(monkeypatch):
    client, _captured = _fake_client(finish_reason="length", completion_tokens=10)
    reply = _ask(monkeypatch, client)
    assert reply.get("_capped") is True


def test_capped_marker_on_token_count_despite_tool_calls_reason(monkeypatch):
    client, _captured = _fake_client(finish_reason="tool_calls", completion_tokens=100)
    reply = _ask(monkeypatch, client)
    assert reply.get("_capped") is True, (
        "providers report 'tool_calls' for truncated batches, so the token"
        " count against max_tokens is the fallback signal"
    )


def test_capped_marker_on_max_tokens_finish_reason(monkeypatch):
    client, _captured = _fake_client(finish_reason="max_tokens", completion_tokens=10)
    reply = _ask(monkeypatch, client)
    assert reply.get("_capped") is True, (
        "Anthropic-native endpoints spell the truncation reason 'max_tokens'"
    )


def test_no_marker_under_the_cap(monkeypatch):
    client, _captured = _fake_client(finish_reason="stop", completion_tokens=99)
    reply = _ask(monkeypatch, client)
    assert "_capped" not in reply


def test_request_messages_strip_internal_keys():
    stripped = ask_utils._request_messages(
        [
            {"role": "assistant", "content": "x", "_capped": True},
            {
                "role": "user",
                "content": "hi",
                "image_tokens": 7,
                "image_path": "/workspace/a.png",
            },
        ]
    )
    assert all(set(message) <= {"role", "content"} for message in stripped)


def _usage_client(usage):
    """A fake client returning one response with the given usage object."""

    class FakeChat:
        def send(self, **request):
            message = SimpleNamespace(content="done", refusal=None, tool_calls=None)
            choice = SimpleNamespace(finish_reason="stop", message=message)
            return SimpleNamespace(choices=[choice], usage=usage)

    return SimpleNamespace(chat=FakeChat())


def _ask_with_usage(monkeypatch, client, usage_callback):
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    ask_utils.ask_question(
        client,
        "test/model",
        [{"role": "user", "content": "hi"}],
        delay=0,
        usage_callback=usage_callback,
    )


def test_usage_callback_receives_tokens_and_cost(monkeypatch):
    details = SimpleNamespace(cached_tokens=40)
    usage = SimpleNamespace(
        prompt_tokens=100, prompt_tokens_details=details, cost=0.0035
    )
    received = []
    _ask_with_usage(
        monkeypatch, _usage_client(usage), lambda *args: received.append(args)
    )
    assert received == [(100, 40, 0.0035)], received


def test_usage_callback_reports_none_for_unset_cost(monkeypatch):
    """An UNSET sentinel (not None) still reaches the callback as None."""
    sentinel = object()
    details = SimpleNamespace(cached_tokens=40)
    usage = SimpleNamespace(
        prompt_tokens=100, prompt_tokens_details=details, cost=sentinel
    )
    received = []
    _ask_with_usage(
        monkeypatch, _usage_client(usage), lambda *args: received.append(args)
    )
    assert received == [(100, 40, None)], received


def test_usage_callback_reports_none_without_cost_field(monkeypatch):
    usage = SimpleNamespace(
        prompt_tokens=100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
    )
    received = []
    _ask_with_usage(
        monkeypatch, _usage_client(usage), lambda *args: received.append(args)
    )
    assert received == [(100, 0, None)], received


def _flaky_client(failures, error):
    """A fake client that raises `error` for the first `failures` sends."""

    class FakeChat:
        def __init__(self):
            self.sends = 0

        def send(self, **request):
            self.sends += 1
            if self.sends <= failures:
                raise error
            message = SimpleNamespace(content="done", refusal=None, tool_calls=None)
            choice = SimpleNamespace(finish_reason="stop", message=message)
            return SimpleNamespace(choices=[choice], usage=None)

    chat = FakeChat()
    return SimpleNamespace(chat=chat), chat


def _ask_flaky(monkeypatch, client):
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    pauses = []
    monkeypatch.setattr(ask_utils.time, "sleep", lambda seconds: pauses.append(seconds))
    return pauses


def test_transport_error_is_retried_and_then_succeeds(monkeypatch):
    """A stalled provider request is re-sent with the documented pauses."""
    client, chat = _flaky_client(2, httpx.ReadTimeout("The read operation timed out"))
    pauses = _ask_flaky(monkeypatch, client)
    reply = ask_utils.ask_question(
        client,
        "test/model",
        [{"role": "user", "content": "hi"}],
        delay=0,
    )
    assert chat.sends == 3, "two retries after the initial stalled request"
    assert pauses == [0, *ask_utils.REQUEST_RETRY_DELAYS_S], (
        "the attempt delay's sleep(0) precedes the two retry pauses"
    )
    assert reply["content"] == "done"


def test_transport_error_exhausts_retries_and_raises(monkeypatch):
    """After the last retry the transport error reaches the caller."""
    client, chat = _flaky_client(99, httpx.ReadTimeout("The read operation timed out"))
    _ask_flaky(monkeypatch, client)
    try:
        ask_utils.ask_question(
            client,
            "test/model",
            [{"role": "user", "content": "hi"}],
            delay=0,
        )
    except httpx.ReadTimeout:
        pass
    else:
        raise AssertionError("the transport error must propagate after retries")
    assert chat.sends == ask_utils.REQUEST_RETRIES + 1


def test_non_transport_errors_are_not_retried(monkeypatch):
    """A server-side refusal-style failure is not retried at this layer."""
    client, chat = _flaky_client(99, RuntimeError("bad request"))
    _ask_flaky(monkeypatch, client)
    try:
        ask_utils.ask_question(
            client,
            "test/model",
            [{"role": "user", "content": "hi"}],
            delay=0,
        )
    except RuntimeError:
        pass
    else:
        raise AssertionError("the non-transport error must propagate")
    assert chat.sends == 1, "non-transport errors must not burn retries"


def test_timeout_ms_rides_the_request(monkeypatch):
    """The per-request timeout override reaches the chat client."""

    class FakeChat:
        def __init__(self):
            self.seen = []

        def send(self, **request):
            self.seen.append(request)
            message = SimpleNamespace(content="done", refusal=None, tool_calls=None)
            choice = SimpleNamespace(finish_reason="stop", message=message)
            return SimpleNamespace(choices=[choice], usage=None)

    chat = FakeChat()
    client = SimpleNamespace(chat=chat)
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    ask_utils.ask_question(
        client,
        "test/model",
        [{"role": "user", "content": "hi"}],
        delay=0,
        timeout_ms=240000,
    )
    assert chat.seen[0]["timeout_ms"] == 240000
    ask_utils.ask_question(
        client,
        "test/model",
        [{"role": "user", "content": "hi"}],
        delay=0,
    )
    assert "timeout_ms" not in chat.seen[1], (
        "without an override the client's configured timeout applies"
    )


def test_cancel_event_ends_the_retries_before_a_resend(monkeypatch):
    """A Stop pressed during a stalled request unwinds instead of re-sending."""
    import threading

    event = threading.Event()
    event.set()
    client, chat = _flaky_client(99, httpx.ReadTimeout("The read operation timed out"))
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    pauses = []
    monkeypatch.setattr(ask_utils.time, "sleep", lambda seconds: pauses.append(seconds))
    try:
        ask_utils.ask_question(
            client,
            "test/model",
            [{"role": "user", "content": "hi"}],
            delay=0,
            cancel_event=event,
        )
    except ask_utils.TurnCancelled:
        pass
    else:
        raise AssertionError("a set cancel event must unwind the request")
    assert chat.sends == 1, "no retry is sent once cancellation is observed"
    assert pauses == [0], "only the attempt delay ran; the retry pause never started"


def test_cancel_during_the_retry_pause_skips_the_remaining_retries(monkeypatch):
    """The pause is a wait on the event, so Stop ends it immediately."""
    import threading

    event = threading.Event()

    class StopMidRequest:
        def __init__(self):
            self.chat = self
            self.sends = 0

        def send(self, **request):
            self.sends += 1
            event.set()
            raise httpx.ReadTimeout("The read operation timed out")

    chat = StopMidRequest()
    monkeypatch.setattr(ask_utils, "load_config", lambda: {"max_output_tokens": 100})
    pauses = []
    monkeypatch.setattr(ask_utils.time, "sleep", lambda seconds: pauses.append(seconds))
    try:
        ask_utils.ask_question(
            chat,
            "test/model",
            [{"role": "user", "content": "hi"}],
            delay=0,
            cancel_event=event,
        )
    except ask_utils.TurnCancelled:
        pass
    else:
        raise AssertionError("cancellation during the pause must unwind the request")
    assert chat.sends == 1, "the pause ended early and no retry was sent"
    assert pauses == [0], "the pause waits on the event, not on time.sleep"


def test_cancel_event_does_not_disturb_a_successful_request():
    import threading

    event = threading.Event()
    event.set()
    client, _captured = _fake_client()
    reply = ask_utils.ask_question(
        client,
        "test/model",
        [{"role": "user", "content": "hi"}],
        delay=0,
        cancel_event=event,
    )
    assert reply["content"] == "done"


def main():
    """Run every ask_utils test and report a summary."""
    run_suite(
        [
            test_capped_marker_on_length_finish_reason,
            test_capped_marker_on_token_count_despite_tool_calls_reason,
            test_capped_marker_on_max_tokens_finish_reason,
            test_no_marker_under_the_cap,
            test_request_messages_strip_internal_keys,
            test_usage_callback_receives_tokens_and_cost,
            test_usage_callback_reports_none_for_unset_cost,
            test_usage_callback_reports_none_without_cost_field,
            test_transport_error_is_retried_and_then_succeeds,
            test_transport_error_exhausts_retries_and_raises,
            test_non_transport_errors_are_not_retried,
            test_timeout_ms_rides_the_request,
            test_cancel_event_ends_the_retries_before_a_resend,
            test_cancel_during_the_retry_pause_skips_the_remaining_retries,
            test_cancel_event_does_not_disturb_a_successful_request,
        ]
    )


if __name__ == "__main__":
    main()
