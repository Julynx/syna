"""Tests for the CLI's sticky usage bar.

Usage events no longer print per-request lines: they update one sticky
bottom-toolbar line through `UsageBarState`, redrawn live from worker
threads (the main loop's own requests and subagent cost forwards carry
the same event type). The renderer mirrors the web chip, including the
Go allowance meter that replaces the dollar segment within the
allowance.
"""

import builtins
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.conversation import ask


def test_bar_shows_a_placeholder_before_the_first_event():
    ask._usage_bar._event = None
    assert ask._usage_bar.render() == ask._USAGE_PLACEHOLDER
    assert ask._usage_toolbar() == f" {ask._USAGE_PLACEHOLDER} "
    print("PASS the bar starts with a placeholder")


def test_bar_renders_context_and_cost():
    ask._usage_bar.update(
        {
            "type": "usage",
            "context_tokens": 7000,
            "context_window": 1000000,
            "cost": 0.42,
        }
    )
    assert ask._usage_bar.render() == "7k/1M ctx · $0.42"
    print("PASS the bar renders the context and the session cost")


def test_bar_holds_only_the_latest_event():
    ask._usage_bar.update(
        {"type": "usage", "context_tokens": 7000, "context_window": None, "cost": 0.1}
    )
    ask._usage_bar.update(
        {"type": "usage", "context_tokens": 9000, "context_window": None, "cost": 0.3}
    )
    assert ask._usage_bar.render() == "9k ctx · $0.30"
    print("PASS the bar keeps the latest numbers")


def test_usage_events_no_longer_print_lines():
    printed = []
    original_print = builtins.print
    builtins.print = lambda *args, **kwargs: printed.append(
        " ".join(str(a) for a in args)
    )
    try:
        ask._print_event(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.1,
            }
        )
    finally:
        builtins.print = original_print
    assert not printed, "usage updates belong on the bar, not in the transcript"
    assert ask._usage_bar.render() == "7k ctx · $0.10"
    print("PASS a usage event updates the bar without printing")


def test_updates_from_a_foreign_thread_reach_the_bar():
    done = threading.Event()

    def report():
        ask._usage_bar.update(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.5,
            }
        )
        done.set()

    thread = threading.Thread(target=report)
    thread.start()
    thread.join()
    assert done.is_set()
    assert ask._usage_bar.render() == "7k ctx · $0.50"
    print("PASS a subagent thread's cost forward lands on the bar")


def test_invalidation_survives_a_missing_app_and_a_broken_redraw(monkeypatch):
    """No session, no app, and a raising redraw are all non-fatal."""
    original = ask._prompt_session
    try:
        ask._prompt_session = None
        ask._invalidate_prompt()

        ask._prompt_session = SimpleNamespace(app=None)
        ask._invalidate_prompt()

        def broken():
            raise RuntimeError("no redraw here")

        ask._prompt_session = SimpleNamespace(app=SimpleNamespace(invalidate=broken))
        ask._invalidate_prompt()
    finally:
        ask._prompt_session = original
    print("PASS invalidation is a safe no-op without a live prompt")


def test_invalidation_reaches_the_prompt_app():
    calls = []
    original = ask._prompt_session
    try:
        ask._prompt_session = SimpleNamespace(
            app=SimpleNamespace(invalidate=lambda: calls.append(True))
        )
        ask._usage_bar.update(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.1,
            }
        )
    finally:
        ask._prompt_session = original
    assert calls, "the live prompt must be told to redraw the bar"
    print("PASS a usage event invalidates the live prompt")


def test_format_usage_mirrors_the_web_chip():
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": 1000000,
                "cost": 0.0003,
            }
        )
        == "7k/1M ctx · $0.0003"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.02,
            }
        )
        == "7k ctx · $0.02"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.0,
                "allowance": {"meter": "Basic", "percent": 63.4, "resets_at": "x"},
            }
        )
        == "7k ctx · Go 63%"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.5,
                "allowance": {"meter": "Basic", "percent": 63, "resets_at": "x"},
            }
        )
        == "7k ctx · $0.50 · Go 63%"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.02,
                "allowance": {
                    "label": "Token Pass",
                    "remaining": 12.34,
                    "resets_at": "x",
                },
            }
        )
        == "7k ctx · $0.02 · Token Pass $12.34"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.0,
                "allowance": {
                    "label": "Token Pass",
                    "remaining": 0.0,
                    "resets_at": "x",
                },
            }
        )
        == "7k ctx · Token Pass $0.00"
    )
    assert (
        ask._format_usage(
            {
                "type": "usage",
                "context_tokens": 7000,
                "context_window": None,
                "cost": 0.0,
                "allowance": {
                    "label": "Token Pass",
                    "percent": 40,
                    "meter": "monthly",
                    "resets_at": "x",
                },
            }
        )
        == "7k ctx · Token Pass 40%"
    )
    print("PASS the renderer matches the chip across endpoints")


def main():
    run_suite(
        [
            test_bar_shows_a_placeholder_before_the_first_event,
            test_bar_renders_context_and_cost,
            test_bar_holds_only_the_latest_event,
            test_usage_events_no_longer_print_lines,
            test_updates_from_a_foreign_thread_reach_the_bar,
            test_invalidation_survives_a_missing_app_and_a_broken_redraw,
            test_invalidation_reaches_the_prompt_app,
            test_format_usage_mirrors_the_web_chip,
        ]
    )


if __name__ == "__main__":
    main()
