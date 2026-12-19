"""End-to-end against a real container engine pod: the empty-output exit-code
text, the dynamic reader budget reaching the tool worker thread, line-aware
elision of a read_file result, and a lone think call — all through
parse_and_execute_tools, the same path the session loop drives.

Skips cleanly when no container engine is reachable.
"""

import sys
from contextlib import suppress
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.config import set_context_window_tokens
from syna.interaction import register_responder, unregister_responder
from syna.protocol.parse import parse_and_execute_tools
from syna.state import (
    create_container,
    destroy_container,
    get_registered_container,
    register_container,
)


def _call(call_id, name, **arguments):
    """One native tool call in the wire shape the parser expects."""
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


_container = None


def _parse(calls):
    """Run one batch through the parser, collecting events."""
    events = []
    outcome = parse_and_execute_tools(
        calls,
        on_tool_event=lambda *a, **k: events.append((a, k)),
        echo_errors=False,
        persist_outputs=False,
    )
    return outcome, events


def test_empty_command_output_names_the_exit_code():
    """`true` produces a zero-byte output file; the reader names the code."""
    outcome, _ = _parse([_call("call_true", "execute_command", command="true")])
    entry = outcome.outputs[0]
    assert entry["status"] == "ok", entry
    assert entry["output"] == "(exit 0, no output)", entry
    assert entry["exit_code"] == 0
    assert entry["saved_to"].startswith("/tool_outputs/"), entry


def test_cleaned_to_empty_output_names_the_exit_code():
    """ANSI-only stdout cleans to empty; the exit code still reaches the body."""
    outcome, _ = _parse(
        [
            _call(
                "call_ansi",
                "execute_command",
                command="printf '\\x1b[31m \\x1b[0m'; exit 3",
            )
        ]
    )
    entry = outcome.outputs[0]
    assert entry["status"] == "error", entry
    assert entry["exit_code"] == 3, entry
    assert entry["output"] == "(exit 3, no output)", entry


def test_worker_thread_budget_bounds_a_real_pod_command():
    """The recorded window drives the reader script inside the pod.

    A tiny window (2000 tokens -> 2400 characters) bounds an 80KB output;
    the model view keeps both ends, proving the worker thread saw the
    recorded window instead of the assumed fallback.
    """
    set_context_window_tokens(2_000)
    try:
        lines = "; ".join(f"echo line-{index}" for index in range(2000))
        outcome, _ = _parse([_call("call_big", "execute_command", command=lines)])
        entry = outcome.outputs[0]
        assert "characters omitted" in entry["output"], entry["output"][:200]
        assert entry["output"].startswith("line-0"), "the head survives"
        assert entry["output"].rstrip().endswith("line-1999"), "the tail survives"
        assert entry["exit_code"] == 0
    finally:
        set_context_window_tokens(None)


def test_read_file_elides_line_aware_and_persists():
    """A long read keeps every numbered line beside the elision pointer.

    The saved file keeps the full text; the history view keeps the line
    count, every line's number, start, and end, and the pointer.
    """
    writer = (
        "python3 -c \"open('/workspace/longdir/big.txt','w').write("
        "''.join(f'{n:4d}  ' + 'x'*300 + chr(10) for n in range(1, 11)))\""
    )
    outcome, _ = _parse(
        [
            _call("call_mk", "execute_command", command="mkdir -p /workspace/longdir"),
            _call("call_write", "execute_command", command=writer),
            _call("call_read1", "read_file", file_path="/workspace/longdir/big.txt"),
        ]
    )
    assert all(entry["status"] == "ok" for entry in outcome.outputs[:2]), (
        outcome.outputs
    )
    full_entry = outcome.outputs[2]
    assert full_entry["status"] == "ok", full_entry
    assert full_entry["output"].startswith("[10 lines]"), full_entry["output"][:100]

    set_context_window_tokens(1_000)
    try:
        outcome2, _ = _parse(
            [_call("call_read2", "read_file", file_path="/workspace/longdir/big.txt")]
        )
        entry = outcome2.outputs[0]
        view = entry["output"]
        assert "full text in /tool_outputs/" in view, view[:300]
        assert view.count("[... truncated ...]") >= 8, view[:400]
        for number in range(1, 11):
            assert f"{number:4d}  " in view, f"line {number}'s number survived"
        assert "[10 lines]" in view, "the line count survives"
        saved_lines = get_registered_container().exec(
            ["bash", "-c", f"wc -l < {entry['saved_to']}"]
        )
        assert saved_lines.strip() == "10", saved_lines
    finally:
        set_context_window_tokens(None)


def test_lone_think_is_recorded():
    """A standalone think call yields the recorded-thought result text."""
    outcome, _ = _parse(
        [_call("call_th", "think", thought="plan: check the output format")]
    )
    entry = outcome.outputs[0]
    assert entry["status"] == "ok", entry
    assert entry["output"] == "(thought recorded)", entry
    assert len(outcome.think_signatures) == 1


def test_edit_file_replaces_lines_through_the_pod():
    """edit_file with the name/args wire shape edits a real pod file."""
    outcome, _ = _parse(
        [
            _call(
                "call_e0",
                "execute_command",
                command="printf 'one\\ntwo\\nthree\\n' > /workspace/edit_target.txt",
            ),
            _call(
                "call_e1",
                "edit_file",
                file_path="/workspace/edit_target.txt",
                operations=[
                    {
                        "name": "replace",
                        "args": {
                            "line_num_or_range": [2, 2],
                            "replace_with_lines": ["TWO"],
                        },
                    }
                ],
            ),
        ]
    )
    assert outcome.outputs[0]["status"] == "ok", outcome.outputs
    entry = outcome.outputs[1]
    assert entry["status"] == "ok", entry
    assert "-two" in entry["output"] and "+TWO" in entry["output"], entry
    content = get_registered_container().exec(
        ["bash", "-c", "cat /workspace/edit_target.txt"]
    )
    assert content.strip() == "one\nTWO\nthree", content


def test_edit_file_string_replace_through_the_pod():
    """A replace_string operation lands through the real pod round-trip."""
    outcome, _ = _parse(
        [
            _call(
                "call_s0",
                "execute_command",
                command="printf 'alpha\\nbeta\\n' > /workspace/string_target.txt",
            ),
            _call(
                "call_s1",
                "edit_file",
                file_path="/workspace/string_target.txt",
                operations=[
                    {
                        "name": "replace_string",
                        "args": {"old_string": "beta", "new_string": "BETA"},
                    }
                ],
            ),
        ]
    )
    entry = outcome.outputs[1]
    assert entry["status"] == "ok", entry
    assert "-beta" in entry["output"] and "+BETA" in entry["output"], entry
    content = get_registered_container().exec(
        ["bash", "-c", "cat /workspace/string_target.txt"]
    )
    assert content.strip() == "alpha\nBETA", content


def test_edit_file_create_only_writes_a_new_pod_file():
    """The create-only branch skips the copy-down and writes straight out."""
    outcome, _ = _parse(
        [
            _call(
                "call_c0",
                "execute_command",
                command="rm -f /workspace/created_by_edit.txt",
            ),
            _call(
                "call_c1",
                "edit_file",
                file_path="/workspace/created_by_edit.txt",
                operations=[{"name": "create", "args": {"lines": ["alpha", "beta"]}}],
            ),
        ]
    )
    entry = outcome.outputs[1]
    assert entry["status"] == "ok", entry
    content = get_registered_container().exec(
        ["bash", "-c", "cat /workspace/created_by_edit.txt"]
    )
    assert content == "alpha\nbeta\n", content


def e2e_main():
    global _container
    try:
        _container = create_container()
    except Exception as exc:
        print(f"SKIP test_e2e_real_pod (no container engine: {exc})")
        return
    register_container(_container)
    register_responder(lambda question, choices: "Allow this call")
    try:
        run_suite(
            [
                test_empty_command_output_names_the_exit_code,
                test_cleaned_to_empty_output_names_the_exit_code,
                test_worker_thread_budget_bounds_a_real_pod_command,
                test_read_file_elides_line_aware_and_persists,
                test_edit_file_replaces_lines_through_the_pod,
                test_edit_file_string_replace_through_the_pod,
                test_edit_file_create_only_writes_a_new_pod_file,
                test_lone_think_is_recorded,
            ]
        )
    finally:
        unregister_responder()
        # Teardown fails open: GitHub's rootless Docker can answer the
        # stop call with a 500 on its rootless network cleanup even when
        # every test passed. A passing run must not die in its cleanup;
        # force-remove what still can be removed and continue.
        try:
            destroy_container(_container)
        except Exception as exc:
            print(f"Container teardown failed ({exc}); forcing removal.")
            with suppress(Exception):
                _container.remove(force=True)


if __name__ == "__main__":
    e2e_main()
