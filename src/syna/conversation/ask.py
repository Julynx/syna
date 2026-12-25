"""CLI entry: setup checks, the welcome banner, and the prompt loop.

The conversation itself is driven by the terminal front-end in
`terminal.py`; this module wires the presentation (event rendering,
prompt_toolkit input, the sticky usage bar) to it.
"""

import secrets
import sys
import threading

from prompt_toolkit import PromptSession
from prompt_toolkit.patch_stdout import patch_stdout

from ..ask_utils import show_welcome
from ..config import get_env, get_logger, load_checkpoints_enabled
from .session import AgentSession, resolve_context_budget
from .terminal import PROMPT_TEXT, TerminalChat, TerminalSession, terminal_command_help

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

_last_status: str | None = None

_prompt_session = None


def _prompt_line() -> str:
    """Read one prompt line through the lazily created prompt session.

    Created on first use rather than at import time: importing the CLI
    must stay side-effect-free for tests and non-console environments,
    where no Windows console buffer exists to attach to. The sticky
    usage bar rides along: a toolbar above the input line that live
    usage events redraw, replacing the per-request usage lines the CLI
    used to print.
    """
    global _prompt_session
    if _prompt_session is None:
        _prompt_session = PromptSession(bottom_toolbar=_usage_toolbar)
    return _prompt_session.prompt(PROMPT_TEXT)


def _invalidate_prompt():
    """Redraw the prompt so the sticky usage bar picks up new numbers.

    Called from foreign threads — turn-loop requests and subagent cost
    forwards alike land here. `Application.invalidate` is thread-safe.
    Before the first prompt there is no app yet, and non-console
    contexts (tests, tooling importing the CLI) have no session at all;
    both are silent no-ops.
    """
    prompt_session = _prompt_session
    if prompt_session is None:
        return
    app = getattr(prompt_session, "app", None)
    if app is None:
        return
    try:
        app.invalidate()
    except Exception:
        get_logger().debug("Usage bar redraw failed", exc_info=True)


_USAGE_PLACEHOLDER = "ctx — · $—"


class UsageBarState:
    """The CLI's sticky usage bar state: the last usage event.

    Usage events arrive on worker threads — the main loop's own
    requests and subagent cost forwards carry the same event type —
    while the toolbar renders on the prompt thread, so one lock covers
    the swap.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._event: dict | None = None

    def update(self, event: dict):
        with self._lock:
            self._event = event
        _invalidate_prompt()

    def render(self) -> str:
        with self._lock:
            event = self._event
        return _format_usage(event) if event is not None else _USAGE_PLACEHOLDER


_usage_bar = UsageBarState()


def _usage_toolbar() -> str:
    """Render the sticky usage bar shown above the input line."""
    return f" {_usage_bar.render()} "


def _print_status(text: str):
    """Print a status line, deduplicating consecutive repeats."""
    global _last_status
    if _last_status == text:
        return
    _last_status = text
    print(f"  + ({text})")


def _format_tokens(value: int) -> str:
    """Compact token notation: 7000 → '7k', 1000000 → '1M'."""
    if value >= 1_000_000:
        millions = value / 1_000_000
        if millions.is_integer():
            return f"{int(millions)}M"
        return f"{millions:.1f}".replace(".0", "") + "M"
    if value >= 1000:
        return f"{value // 1000}k"
    return str(value)


def _format_allowance(allowance) -> str | None:
    """Render an endpoint allowance as a percent meter or credit balance.

    Go reports the binding meter as a percentage. Vercel Token Pass
    reports the remaining pass credit in USD. Either shape carries an
    optional label; the legacy Go shape without one still reads 'Go'.
    """
    if not isinstance(allowance, dict):
        return None
    label = allowance.get("label") or "Go"
    percent = allowance.get("percent")
    if isinstance(percent, (int, float)) and not isinstance(percent, bool):
        return f"{label} {round(percent)}%"
    remaining = allowance.get("remaining")
    if isinstance(remaining, (int, float)) and not isinstance(remaining, bool):
        return f"{label} ${remaining:.2f}"
    return None


def _format_usage(event) -> str:
    """Render one usage event like the web chip: '7k/1M ctx · $0.0003'.

    On Go the binding allowance meter replaces the zero dollar segment
    within its allowance, and a non-zero cost (Extra Usage) keeps its
    dollar segment beside the meter. On Vercel AI Gateway the Token Pass
    remaining credit sits beside the session cost. Returns '' when there
    is nothing to show.
    """
    parts = []
    context_tokens = event.get("context_tokens")
    if isinstance(context_tokens, int) and context_tokens >= 0:
        context_window = event.get("context_window")
        if isinstance(context_window, int) and context_window > context_tokens:
            parts.append(
                f"{_format_tokens(context_tokens)}/{_format_tokens(context_window)} ctx"
            )
        else:
            parts.append(f"{_format_tokens(context_tokens)} ctx")
    cost = event.get("cost")
    cost_text = (
        f"${cost:.2f}"
        if isinstance(cost, (int, float)) and cost >= 0.01
        else f"${cost:.4f}"
        if isinstance(cost, (int, float))
        else None
    )
    allowance_text = _format_allowance(event.get("allowance"))
    has_allowance = allowance_text is not None
    if cost_text is not None and (
        not has_allowance or (isinstance(cost, (int, float)) and cost > 0)
    ):
        parts.append(cost_text)
    if allowance_text is not None:
        parts.append(allowance_text)
    return " · ".join(parts)


def _print_tool_call(event):
    """Render one tool_call event: started, finished, failed, or skipped."""
    status = event.get("status")
    signature = str(event.get("signature", "")).strip()[:64].replace("\n", " ")
    if status == "started":
        _print_status(f"Running {signature}...")
        return
    if status == "skipped":
        print(f"  + │Skipped '{signature}...' (an earlier call in the batch failed)")
        _print_status("Thinking...")
        return
    if status != "finished":
        return
    shared = event.get("structured_output")
    if isinstance(shared, dict) and "path" in shared:
        print(f"  + │Shared '{shared.get('name', '')}'")
        print(f"    └─ Save it locally with: /get-from {shared['path']}")
        _print_status("Thinking...")
        return
    output = str(event.get("output_preview", "")).strip()[:64]
    if event.get("failed"):
        print(f"  + ✗Failed '{signature}...'")
    else:
        print(f"  + │Used tool '{signature}...'")
    print(f"    └─ {output}...")
    _print_status("Thinking...")


def _print_event(event):
    """Render session events with the classic CLI look and feel."""
    kind = event["type"]
    if kind == "status":
        if not event.get("quiet"):
            _print_status(event["text"])
    elif kind == "tool_call":
        _print_tool_call(event)
    elif kind == "model_message":
        print(f"\n[Syna]: {event['content']}\n")
    elif kind == "compaction":
        print(f"\n----- Compaction -----\n{event['summary']}\n")
    elif kind == "usage":
        _usage_bar.update(event)
    elif kind == "background_done":
        summary = str(event.get("summary", "")).strip()
        kind_name = str(event.get("kind", "work"))
        background_id = str(event.get("id", ""))
        print(f"  + │Background {kind_name} '{background_id}': {summary}")
    elif kind == "error":
        print(f"\n  ! ({event['text']})")
    elif kind == "info":
        print(f"  + ({event['text']})")


def _create_conversation() -> TerminalSession:
    """Create an agent session and its terminal worker."""
    from ..config import DEFAULT_MODEL

    model = get_env().get("MODEL") or DEFAULT_MODEL
    session = AgentSession(
        on_event=lambda event: _print_event(event),
        persist_outputs=True,
        context_budget_tokens=resolve_context_budget(model),
        # The web server passes its client id; the CLI mints its own
        # conversation id, which OpenCode Go's required session header
        # rides on.
        session_id=f"syna-cli-{secrets.token_hex(8)}",
    )
    terminal = TerminalSession(
        session,
        notify=print,
        checkpoints_enabled=load_checkpoints_enabled(),
    )
    return terminal


def check_setup() -> None:
    """Verify that Syna is configured before starting the CLI session."""
    from .. import setup
    from ..config import get_data_home

    if setup.setup_incomplete():
        status = setup.config_status()
        print("\n  ! Syna is not configured yet.\n")
        if not status["has_key"] and status["needs_key"]:
            print("    Missing API key in .env.")
        elif not status["has_model"]:
            print("    Missing MODEL in .env.")
        elif not _unleashed() and not setup.detect_engine().found:
            print("    No container engine (Podman or Docker) found on your system.")
        print("\n    To configure Syna through the first-run wizard, run:")
        if _unleashed():
            print("      syna --unleashed (starts the web server without a container)")
        else:
            print("      syna         (starts the web server and opens the wizard)")
            print("      syna-setup   (opens the wizard directly)")
        print()
        print(
            f"    Or configure your settings manually in:\n      {get_data_home() / '.env'}\n"
        )
        sys.exit(1)


def ask_loop():
    """Run the interactive conversation loop."""
    check_setup()
    show_welcome()
    print(terminal_command_help())
    print()
    chat = TerminalChat(
        terminal=_create_conversation(),
        conversation_factory=_create_conversation,
        say=print,
        read_line=_prompt_line,
    )
    with patch_stdout():
        chat.run()


def _unleashed() -> bool:
    """Whether startup is using direct host execution."""
    from ..runtime import is_unleashed

    return is_unleashed()
