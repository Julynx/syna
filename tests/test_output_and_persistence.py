"""Tests for output cleaning, bounded rendering, and pod-side output persistence."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from syna.capabilities.tools import TOOL_REGISTRY
from syna.interaction import register_responder, unregister_responder
from syna.protocol.output import (
    NO_OUTPUT_TEXT,
    bounded_output,
    collapse_progress_lines,
    head_and_tail,
    strip_ansi_escapes,
)
from syna.protocol.parse import parse_and_execute_tools
from syna.state import register_container, unregister_container


class FakePod:
    """Records exec and copy_to calls, standing in for a bollard Container."""

    def __init__(self):
        self.exec_calls: list[list[str]] = []
        self.copied: list[tuple[str, str]] = []

    def exec(self, argv, **kwargs):
        self.exec_calls.append(argv)
        return ""

    def copy_to(self, host_path: str, pod_dir: str):
        content = None
        host_file = Path(host_path)
        if host_file.exists():
            content = host_file.read_text(encoding="utf-8")
        self.copied.append((host_path, pod_dir, content))


def test_strip_ansi_escapes():
    text = "\x1b[32mgreen\x1b[0m plain \x1b[2Kerased"
    assert strip_ansi_escapes(text) == "green plain erased"


def test_collapse_progress_lines():
    text = "downloading 10%\rdownloading 50%\rdownloading 100%\ndone"
    assert collapse_progress_lines(text) == "downloading 100%\ndone"


def test_head_and_tail_short_text_untouched():
    text = "short"
    assert head_and_tail(text, 100, "/tool_outputs/a.txt") == text


def test_head_and_tail_keeps_both_ends():
    """A single long line keeps its head and tail around the marker."""
    text = "A" * 500 + "MIDDLE" + "B" * 500
    cut = head_and_tail(text, 200, "/tool_outputs/a.txt")
    assert cut.startswith("A" * 50), "the head survives"
    assert "[... truncated ...]" in cut
    first_line = cut.split("\n")[0]
    assert first_line.endswith("B" * 50), "the tail survives"
    assert "MIDDLE" not in cut
    assert len(cut) <= 200
    assert "[full text in /tool_outputs/a.txt]" in cut


def test_head_and_tail_preserves_line_structure():
    """Multi-line output keeps every line and its start and end.

    read_file renders numbered lines; cutting line middles must keep the
    numbers, so a follow-up edit targets the same lines.
    """
    lines = [f"{number:4d}  {'x' * 300}" for number in range(1, 11)]
    text = "\n".join(lines)
    # Ten 306-char lines can shed at most 10 * (306 - 19 - 2 * 24) chars,
    # so 700 is the smallest budget the line-aware phase can meet.
    cut = head_and_tail(text, 700, None)
    cut_lines = cut.split("\n")
    assert len(cut_lines) == 10, "line count must survive"
    for number, line in enumerate(cut_lines, start=1):
        assert line.startswith(f"{number:4d}  "), "line start and number survive"
        assert "[... truncated ...]" in line, "the middle is marked"
    assert len(cut) <= 700


def test_head_and_tail_falls_back_when_lines_cannot_fit():
    """Many short lines leave nothing to trim: cut the middle of the text.

    The fallback must honor the budget too, omission marker included.
    """
    text = "\n".join("ab" for _ in range(1000))
    cut = head_and_tail(text, 200, None)
    assert "characters omitted" in cut
    assert cut.startswith("ab\nab")
    assert cut.endswith("\nab\nab")
    assert len(cut) <= 200

    located = head_and_tail(text, 200, "/tool_outputs/c.txt")
    assert "characters omitted in /tool_outputs/c.txt" in located
    assert len(located) <= 200


def test_head_and_tail_pointer_counts_toward_the_budget():
    text = "y" * 3000
    cut = head_and_tail(text, 200, "/tool_outputs/b.txt")
    assert len(cut) <= 200
    assert cut.rstrip().endswith("[full text in /tool_outputs/b.txt]")


def test_bounded_output_empty_becomes_placeholder():
    assert bounded_output("", 100) == NO_OUTPUT_TEXT
    assert bounded_output("\n  \r\n", 100) == NO_OUTPUT_TEXT


def test_bounded_output_cleans_before_counting():
    """ANSI stripping happens before the budget: a 50-char line at a 30
    budget is too short to cut line-wise, so the text middle is cut."""
    text = "\x1b[31m" + "x" * 50 + "\x1b[0m"
    result = bounded_output(text, 30, None)
    assert "\x1b" not in result
    assert "characters omitted" in result


def test_output_limit_scales_with_the_context_window():
    """No configured limit: the budget is 30% of the model's window.

    The session sets the window each turn; when it is unknown, the
    largest context in common use is assumed. The session global is
    restored so other tests see the fallback. The config is stubbed so
    a developer's local `max_command_output_chars` cannot skew the run.
    """
    import syna.config as config_module
    from syna.config import load_output_limit_chars, set_context_window_tokens

    original = config_module.load_config
    config_module.load_config = lambda: {"max_command_output_chars": None}
    set_context_window_tokens(None)
    try:
        assert load_output_limit_chars() == 300_000, (
            "an unknown window falls back to the configured context budget"
        )
        set_context_window_tokens(200_000)
        assert load_output_limit_chars() == 240_000
        set_context_window_tokens(1_000_000)
        assert load_output_limit_chars() == 1_200_000
        # The fallback honors a configured context_budget_tokens, and a
        # bogus one falls back to the default like the budget itself.
        set_context_window_tokens(None)
        config_module.load_config = lambda: {
            "max_command_output_chars": None,
            "context_budget_tokens": 400_000,
        }
        assert load_output_limit_chars() == 480_000
        config_module.load_config = lambda: {
            "max_command_output_chars": None,
            "context_budget_tokens": "banana",
        }
        assert load_output_limit_chars() == 300_000
    finally:
        config_module.load_config = original
        set_context_window_tokens(None)


def test_invalid_configured_output_limit_falls_back_to_dynamic():
    """A hostile hand edit must not crash every tool batch or go unbounded.

    A string, a boolean, zero, or a negative is an unusable limit: the
    dynamic budget applies instead, the way a bogus
    `context_budget_tokens` falls back to its default. Numeric strings
    are rejected too: the settings modal and API send numbers or null,
    so a string in the file is a hand edit gone wrong, not a choice.
    """
    import syna.config as config_module
    from syna.config import load_output_limit_chars, set_context_window_tokens

    original = config_module.load_config
    config_module.load_config = lambda: {"max_command_output_chars": None}
    set_context_window_tokens(200_000)
    try:
        assert load_output_limit_chars() == 240_000, "the dynamic baseline"
        for bad in ("banana", "12000", True, False, 0, -5):
            config_module.load_config = lambda bad=bad: {
                "max_command_output_chars": bad
            }
            assert load_output_limit_chars() == 240_000, f"{bad!r} must fall back"
        # NaN and Infinity parse out of a hand-edited JSON file (Python's
        # json accepts the literals); int() on either raises, so both must
        # fall back exactly like the other unusable shapes.
        for bad_literal in ("NaN", "Infinity", "-Infinity"):
            config_module.load_config = lambda bad_literal=bad_literal: json.loads(
                '{"max_command_output_chars": ' + bad_literal + "}"
            )
            assert load_output_limit_chars() == 240_000, f"{bad_literal} must fall back"
        for good, expected in ((12_000, 12_000), (40000.0, 40_000)):
            config_module.load_config = lambda good=good: {
                "max_command_output_chars": good
            }
            assert load_output_limit_chars() == expected, f"{good!r} must win"
    finally:
        config_module.load_config = original
        set_context_window_tokens(None)


def _parse_with_pod(tool_calls, pod: FakePod):
    register_container(pod)
    register_responder(lambda question, choices: "Allow this call")
    try:
        return parse_and_execute_tools(tool_calls, echo_errors=False)
    finally:
        unregister_responder()
        unregister_container()


def test_persistence_saves_host_tool_output_to_pod():
    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    pod = FakePod()
    try:
        call = [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "smoke_tool",
                    "arguments": json.dumps({"label": "persist"}),
                },
            }
        ]
        outcome = _parse_with_pod(call, pod)
    finally:
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert outcome.structural_error is None
    saved_to = outcome.outputs[0]["saved_to"]
    assert saved_to is not None
    assert saved_to.startswith("/tool_outputs/")
    assert saved_to.endswith("_smoke_tool.txt")

    assert pod.exec_calls == [
        ["bash", "-c", "mkdir -p /tool_outputs"],
        ["bash", "-c", f"chmod 444 {saved_to}"],
    ]
    assert len(pod.copied) == 1
    host_path, pod_dir, content = pod.copied[0]
    assert pod_dir == "/tool_outputs"
    assert Path(host_path).name == saved_to.rsplit("/", 1)[1]
    assert content == "ran: persist"


def test_persistence_skipped_for_pod_native_tools():
    pod = FakePod()

    def fake_execute(command: str = "true") -> str:
        from syna.state import set_last_exit_code

        set_last_exit_code(0)
        return "simulated view"

    original_exec = TOOL_REGISTRY["execute_command"]
    TOOL_REGISTRY["execute_command"] = fake_execute
    try:
        call = [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "execute_command",
                    "arguments": json.dumps({"command": "true"}),
                },
            }
        ]
        outcome = _parse_with_pod(call, pod)
    finally:
        TOOL_REGISTRY["execute_command"] = original_exec

    assert outcome.structural_error is None
    saved_to = outcome.outputs[0]["saved_to"]
    assert saved_to is not None
    assert saved_to.endswith("_execute_command.txt")
    assert pod.copied == []
    assert "simulated view" in outcome.outputs[0]["output"]


def test_persistence_failure_keeps_output_and_drops_saved_to():
    class BrokenPod(FakePod):
        def exec(self, argv, **kwargs):
            raise RuntimeError("pod offline")

    TOOL_REGISTRY["smoke_tool"] = lambda label="unlabeled": f"ran: {label}"
    try:
        call = [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "smoke_tool",
                    "arguments": json.dumps({"label": "persist"}),
                },
            }
        ]
        outcome = _parse_with_pod(call, BrokenPod())
    finally:
        TOOL_REGISTRY.pop("smoke_tool", None)

    assert outcome.structural_error is None
    assert outcome.outputs[0]["output"] == "ran: persist"
    assert "saved_to" not in outcome.outputs[0]


def main():
    test_strip_ansi_escapes()
    test_collapse_progress_lines()
    test_head_and_tail_short_text_untouched()
    test_head_and_tail_keeps_both_ends()
    test_bounded_output_empty_becomes_placeholder()
    test_bounded_output_cleans_before_counting()
    test_head_and_tail_preserves_line_structure()
    test_head_and_tail_falls_back_when_lines_cannot_fit()
    test_head_and_tail_pointer_counts_toward_the_budget()
    test_output_limit_scales_with_the_context_window()
    test_invalid_configured_output_limit_falls_back_to_dynamic()
    test_persistence_saves_host_tool_output_to_pod()
    test_persistence_skipped_for_pod_native_tools()
    test_persistence_failure_keeps_output_and_drops_saved_to()
    print("ALL OUTPUT AND PERSISTENCE TESTS PASSED")


if __name__ == "__main__":
    main()
