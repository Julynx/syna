"""Tests for tool permission defaults, validation, and enforcement."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities import tools
from syna.permissions import (
    ACTION_TOOL_NAMES,
    DEFAULT_TOOL_PERMISSIONS,
    WORKFLOW_TOOL_NAMES,
    normalize_tool_permissions,
)
from syna.capabilities.tools import TOOL_REGISTRY
from syna.permissions import (
    ACTION_TOOL_NAMES,
    DEFAULT_TOOL_PERMISSIONS,
    WORKFLOW_TOOL_NAMES,
    normalize_tool_permissions,
    permission_for,
)
from syna.protocol import parse
from syna.protocol.tool_schemas import get_tool_definitions
from syna.state import set_last_exit_code
from syna import permissions
from syna.interaction import register_responder, unregister_responder


def _tool_call(arguments: dict) -> dict:
    """Build an execute_command call in the provider's wire format."""
    return {
        "id": "permission-test",
        "type": "function",
        "function": {
            "name": "execute_command",
            "arguments": json.dumps(arguments),
        },
    }


def _permission_config(policy: str) -> dict:
    """Return a config map with one execute_command policy override."""
    return {"tool_permissions": {**DEFAULT_TOOL_PERMISSIONS, "execute_command": policy}}


def test_all_action_tools_default_to_ask():
    """Every setting uses Ask unless the user changes it."""
    assert set(DEFAULT_TOOL_PERMISSIONS) == set(ACTION_TOOL_NAMES)
    assert set(DEFAULT_TOOL_PERMISSIONS.values()) == {"ask"}
    assert set(TOOL_REGISTRY) - WORKFLOW_TOOL_NAMES == set(ACTION_TOOL_NAMES)


def test_permission_values_are_validated(monkeypatch):
    """Invalid values cannot be saved; unknown tools are dropped with a warning."""
    assert (
        normalize_tool_permissions({"execute_command": "allow"})["execute_command"]
        == "allow"
    )
    dropped = normalize_tool_permissions(
        {"execute_command": "ask", "invented_tool": "allow"}
    )
    assert "invented_tool" not in dropped
    assert dropped["execute_command"] == "ask"
    for permissions_map in (
        {"execute_command": "sometimes"},
        [],
    ):
        try:
            normalize_tool_permissions(permissions_map)
        except ValueError:
            continue
        raise AssertionError(f"Accepted invalid permissions: {permissions_map!r}")


def test_deny_policy_skips_the_tool(monkeypatch):
    """Deny returns a tool error without calling the action."""
    calls = []

    def fake_execute(command: str, arguments: list[str] | None = None):
        calls.append(command)
        return "ran"

    monkeypatch.setitem(tools.TOOL_REGISTRY, "execute_command", fake_execute)
    monkeypatch.setattr(permissions, "load_config", lambda: _permission_config("deny"))
    set_last_exit_code(None)
    outcome = parse.parse_and_execute_tools(
        [_tool_call({"command": "should-not-run"})],
        echo_errors=False,
    )
    assert calls == []
    assert outcome.outputs[0]["status"] == "error"
    assert "set to Deny" in outcome.outputs[0]["output"]


def test_ask_policy_requires_and_uses_per_call_approval(monkeypatch):
    """Ask requests one approval before dispatch and then runs the tool."""
    calls = []
    questions = []

    def fake_execute(command: str, arguments: list[str] | None = None):
        calls.append(command)
        return "ran"

    monkeypatch.setitem(tools.TOOL_REGISTRY, "execute_command", fake_execute)
    monkeypatch.setattr(permissions, "load_config", lambda: _permission_config("ask"))

    def approve(question, choices):
        questions.append((question, choices))
        return "Allow this call"

    register_responder(approve)
    try:
        outcome = parse.parse_and_execute_tools(
            [_tool_call({"command": "run-once"})],
            echo_errors=False,
        )
    finally:
        unregister_responder()
    assert calls == ["run-once"]
    assert outcome.outputs[0]["status"] == "ok"
    assert "Allow this call to execute_command?" in questions[0][0]
    assert questions[0][1] == ["Allow this call", "Deny this call"]


def test_ask_without_interactive_user_fails_closed(monkeypatch):
    """A missing approval interface never silently authorizes a tool."""
    calls = []

    def fake_execute(command: str, arguments: list[str] | None = None):
        calls.append(command)
        return "ran"

    monkeypatch.setitem(tools.TOOL_REGISTRY, "execute_command", fake_execute)
    monkeypatch.setattr(permissions, "load_config", lambda: _permission_config("ask"))
    unregister_responder()
    outcome = parse.parse_and_execute_tools(
        [_tool_call({"command": "should-not-run"})],
        echo_errors=False,
    )
    assert calls == []
    assert outcome.outputs[0]["status"] == "error"
    assert "no interactive user" in outcome.outputs[0]["output"] or (
        "Permission question could not be answered" in outcome.outputs[0]["output"]
    )


def test_review_work_is_a_workflow_tool():
    """The read-only reviewer is not gated behind per-call approvals."""
    assert permission_for("review_work") == "allow"
    assert "review_work" not in DEFAULT_TOOL_PERMISSIONS
    schemas = get_tool_definitions()
    gated_names = {
        tool["function"]["name"]
        for tool in schemas
        if tool["function"]["name"] in DEFAULT_TOOL_PERMISSIONS
    }
    assert "review_work" not in gated_names


def main():
    """Run the permission test suite."""
    run_suite(
        [
            test_all_action_tools_default_to_ask,
            test_permission_values_are_validated,
            test_review_work_is_a_workflow_tool,
            test_deny_policy_skips_the_tool,
            test_ask_policy_requires_and_uses_per_call_approval,
            test_ask_without_interactive_user_fails_closed,
        ]
    )


if __name__ == "__main__":
    main()
