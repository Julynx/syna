"""Tests for the think tool's guard against tool calls embedded as text."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _runner import run_suite

from syna.capabilities.tools import think

MARKER = chr(60) + "tool_call" + chr(62) + "execute_command"


def test_phantom_in_thought_returns_a_corrective_notice():
    result = think("Let me check the plan. " + MARKER + " and act on it.")
    assert result.startswith("(noted)"), result
    assert "execute_command" in result, result
    assert "never" in result and "executed" in result, result
    assert result.index("never") < result.index("executed"), result
    print("PASS phantom thought returns a corrective notice")


def test_clean_thought_still_returns_noted():
    assert think("Just a plan, no tool calls in it.") == "(noted)"
    print("PASS clean thought still returns (noted)")


def test_tools_source_does_not_carry_the_raw_marker():
    source = (
        Path(__file__)
        .resolve()
        .parent.parent.joinpath("src", "syna", "capabilities", "tools.py")
        .read_text(encoding="utf-8")
    )
    probe = chr(60) + "tool_call"
    assert probe not in source, (
        "tools.py must not carry the raw marker sequence in plain text;"
        " assemble it from chr(60) instead"
    )
    print("PASS tools.py source carries no raw marker")


def main():
    run_suite(
        [
            test_phantom_in_thought_returns_a_corrective_notice,
            test_clean_thought_still_returns_noted,
            test_tools_source_does_not_carry_the_raw_marker,
        ]
    )


if __name__ == "__main__":
    main()
