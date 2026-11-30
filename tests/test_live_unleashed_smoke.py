"""One-call live sanity check for direct host command execution.

Run manually with a configured model provider:

    python tests/test_live_unleashed_smoke.py

The test writes one marker file inside a temporary workspace and removes it
when the run ends. It is excluded from CI because it makes a live model call.
"""

import os
import shlex
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from syna.config import get_env
from syna.conversation.session import AgentSession
from syna.interaction import InteractionError, register_responder, unregister_responder
from syna.permissions import ACTION_TOOL_NAMES
from syna.protocol import parse
from syna.runtime import configure_runtime


def main() -> None:
    """Run one live agent turn that writes a host-workspace marker."""
    api_key = get_env().get("OPENROUTER_API_KEY") or ""
    if not api_key or api_key == "sk-ci-dummy":
        print("SKIP unleashed smoke (no live model API key is configured)")
        return

    marker_name = "syna-unleashed-smoke.txt"
    marker_contents = "UNLEASHED_SMOKE_OK"
    python_source = (
        "from pathlib import Path; "
        f"Path('{marker_name}').write_text('{marker_contents}', encoding='utf-8')"
    )
    if os.name == "nt":
        command = f"& '{sys.executable}' -c \"{python_source}\""
    else:
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(python_source)}"
    permission_calls = 0
    original_permission_for = parse.permission_for

    def smoke_permission(tool_name: str) -> str:
        """Ask for the one host command and block other action tools."""
        return (
            "ask"
            if tool_name == "execute_command"
            else (
                "deny"
                if tool_name in ACTION_TOOL_NAMES
                else original_permission_for(tool_name)
            )
        )

    def approve_once(question: str, choices: list[str]) -> str:
        """Approve only the first execute_command permission request."""
        nonlocal permission_calls
        permission_calls += 1
        if (
            permission_calls == 1
            and question.startswith("Allow this call to execute_command?")
            and "Allow this call" in choices
        ):
            return "Allow this call"
        return "Deny this call"

    with tempfile.TemporaryDirectory(prefix="syna-live-unleashed-") as root:
        workspace = Path(root)
        configure_runtime(True, workspace)
        session = AgentSession(
            on_event=lambda event: print(
                f"[{event.get('type')}] {event.get('name', event.get('text', ''))}"
            ),
            request_delay=0,
            persist_outputs=True,
            session_id="unleashed-smoke",
        )
        session.dump_path = None
        session.max_steps_per_turn = 5
        parse.permission_for = smoke_permission
        register_responder(approve_once)
        try:
            session.run_turn(
                "Use execute_command exactly once to run this command, then report"
                " whether the marker file was written. Do not use any other action"
                " tool.\n\n"
                f"Command: {command}"
            )
            marker_path = workspace / marker_name
            if not marker_path.is_file():
                raise AssertionError("The host command did not create its marker.")
            if marker_path.read_text(encoding="utf-8") != marker_contents:
                raise AssertionError("The host command wrote unexpected marker data.")
            if permission_calls < 1:
                raise AssertionError("The host command never asked for approval.")
            print("PASS one live approved command ran in the host workspace")
        finally:
            unregister_responder()
            parse.permission_for = original_permission_for
            try:
                session.close()
            finally:
                configure_runtime(False)


if __name__ == "__main__":
    main()
