"""Live check of OpenCode Go support: real endpoint, real key (manual run).

Run with Syna configured for Go (OPENROUTER_API_KEY holding an `oc_sk_`
Console key and BASE_URL set to
https://opencode.ai/inference/go/openai/v1):

    python tests/test_live_opencode_go.py

Covers, in order: the models-list fetch (context window and image
support), a one-token chat completion carrying the required session
header, one tool-call round-trip, and the usage meters. Makes a handful
of tiny paid requests; excluded from CI.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from syna.config import get_env
from syna.conversation import session as session_module

key = get_env().get("OPENROUTER_API_KEY") or ""
base_url = session_module.load_base_url()
if not key.startswith("oc_sk_") or not session_module.is_opencode_go():
    print(
        "SKIP test_live_opencode_go"
        " (needs an oc_sk_ Console key and BASE_URL pointing at Go;"
        " see the module docstring)"
    )
    sys.exit(0)

from syna.ask_utils import ask_question
from syna.conversation.session import (
    _fetch_go_allowance,
    _load_go_model_facts,
    create_model_client,
)


def main() -> None:
    """Probe Go end to end with a handful of tiny requests."""
    lengths, _image_support = _load_go_model_facts(key)
    if not lengths:
        raise SystemExit("LIVE TEST FAILED: the Go models list came back empty")
    print(f"MODELS: {len(lengths)} models, context windows fetched")

    model = (get_env().get("MODEL") or "").strip() or "glm-5.3-flash"
    with create_model_client() as client:
        reply = ask_question(
            client,
            model,
            [{"role": "user", "content": "Reply with the single word: ok"}],
            delay=0,
            effort="low",
            session_id="syna-live-go-check",
        )
        if "ok" not in (reply.get("content") or "").lower():
            raise SystemExit(f"LIVE TEST FAILED: unexpected reply {reply}")
        print("CHAT: the session header and effort object were accepted")

        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get current weather for a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ]
        call = ask_question(
            client,
            model,
            [{"role": "user", "content": "Call get_weather for Tokyo."}],
            delay=0,
            effort="low",
            session_id="syna-live-go-check",
            tools=tools,
            tool_choice="auto",
        )
        if not call.get("tool_calls"):
            raise SystemExit(f"LIVE TEST FAILED: no tool calls in {call}")
        print("TOOLS: the tool-call round-trip survived the endpoint")

    binding = _fetch_go_allowance(key)
    if not binding or not isinstance(binding.get("percent"), int):
        raise SystemExit(f"LIVE TEST FAILED: no usable allowance meter {binding}")
    print(
        f"USAGE: binding meter {binding['meter']} at"
        f" {binding['percent']}%, resets {binding['resets_at']}"
    )

    events = []

    def on_event(event):
        events.append(event)
        kind = event.get("type")
        name = event.get("name") or event.get("text") or ""
        print(f"  [{kind}] {str(name)[:80]}")

    from syna.conversation.session import AgentSession

    session = AgentSession(
        on_event=on_event, request_delay=0, session_id="syna-live-go-check"
    )
    session.run_turn(
        "Call the think tool once with a one-sentence note, then reply with"
        " exactly: turn complete"
    )
    kinds = [event.get("type") for event in events]
    if "error" in kinds:
        raise SystemExit("LIVE TEST FAILED: the turn errored")
    if "tool_call" not in kinds:
        raise SystemExit("LIVE TEST FAILED: the model never called a tool")
    if "model_message" not in kinds or "turn complete" not in " ".join(
        str(event.get("content", "")) for event in events
    ):
        raise SystemExit("LIVE TEST FAILED: no final reply after the tool call")
    usage_events = [event for event in events if event.get("type") == "usage"]
    if not usage_events or "allowance" not in usage_events[0]:
        raise SystemExit(
            f"LIVE TEST FAILED: the usage event carries no allowance"
            f" ({usage_events[:1]})"
        )
    print(
        "TURN: full loop on Go — tool call, tool result leg, final reply,"
        " usage event with allowance"
    )
    print("LIVE TEST PASS")


if __name__ == "__main__":
    main()
