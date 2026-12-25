"""Adversarial work verification through an isolated reviewer request.

The review_work tool hands the latest task's results to a separate
reviewer model session: a fresh client, a single-turn conversation, and
no tools. The reviewer receives its system prompt, the last
`verify_log_tail_chars` characters of the agent's serialized message
history, and the summary the agent intends to report. Nothing from this
exchange touches the agent's own history or the chat UI: the tool call
and its returned report are the only trace, exactly like any other tool.
"""

import json
import threading
import uuid

from ..ask_utils import TurnCancelled, ask_question
from ..config import (
    default_model_for_base_url,
    get_env,
    get_logger,
    is_openrouter_base_url,
    is_vercel_ai_gateway_base_url,
    load_request_timeout_ms,
    load_verify_log_tail_chars,
    read_asset_text,
)
from ..protocol.images import redact_image_data
from ..state import get_cost_sink

REVIEW_TOOL_NAME = "review_work"
DEFAULT_VERIFIER_EFFORT = "high"

_review_log = threading.local()


def set_conversation_log_provider(provider) -> None:
    """Record the callable returning the conversation snapshot to review."""
    _review_log.provider = provider


def pop_conversation_log_provider() -> None:
    """Forget the conversation snapshot provider on this thread."""
    _review_log.provider = None


def current_conversation_log_provider():
    """Return this thread's provider, or None outside an agent turn."""
    return getattr(_review_log, "provider", None)


def set_turn_cancel_event(event) -> None:
    """Record the running turn's cancellation event for the reviewer."""
    _review_log.turn_cancel_event = event


def pop_turn_cancel_event() -> None:
    """Forget the turn cancellation event on this thread."""
    _review_log.turn_cancel_event = None


def current_turn_cancel_event():
    """Return this thread's turn cancellation event, or None outside a turn."""
    return getattr(_review_log, "turn_cancel_event", None)


def load_verifier_model() -> str | None:
    """Return the reviewer model, defaulting to the agent's own model."""
    env = get_env()
    return (
        env.get("VERIFIER_MODEL")
        or env.get("MODEL")
        or default_model_for_base_url(env.get("BASE_URL"))
    )


def load_verifier_effort() -> str | None:
    """Return the reviewer's reasoning effort (VERIFIER_MODEL_EFFORT).

    An explicit value is always sent. Unset, the default 'high' applies
    on OpenRouter and Vercel AI Gateway, which accept the shared
    reasoning object. Strict custom OpenAI-compatible endpoints may
    reject the field as unknown, so unset omits it there and the
    provider's own default applies.
    """
    value = (get_env().get("VERIFIER_MODEL_EFFORT") or "").strip().lower()
    if value:
        return value
    base_url = get_env().get("BASE_URL")
    if not (
        is_openrouter_base_url(base_url) or is_vercel_ai_gateway_base_url(base_url)
    ):
        return None
    return DEFAULT_VERIFIER_EFFORT


def build_verifier_messages(log_tail: str, summary: str) -> list[dict]:
    """Assemble the reviewer's two-message conversation."""
    verifier_prompt = read_asset_text("verifier_prompt.md")
    user_body = (
        "```text\n"
        f"Last {len(log_tail)} chars of agent execution log\n"
        f"{log_tail}\n"
        "```\n\n"
        "What the model intends to respond to the user as a result of the"
        " task (excluding deliverables to save bandwidth):\n\n"
        f"{summary}"
    )
    return [
        {"role": "system", "content": verifier_prompt},
        {"role": "user", "content": user_body},
    ]


def run_verification(summary: str):
    """Run the isolated review request; return its text or an error dict.

    Follows the inspect_image convention: never raises, never stops the
    tool batch: failures come back as {'error': ...} so the agent knows
    verification did not happen. The request is the session's largest
    single request (the serialized conversation tail at high effort), so
    it gets twice the normal read timeout; a Stop pressed during it
    aborts the request at the transport-retry boundary and the tool
    reports the cancellation instead of a failure. When the dispatch
    context carries a cost sink (any agent turn), the reviewer's spend
    folds into the calling session's totals through it, so the review's
    price shows on the session's front-ends like subagent spend does.
    """
    logger = get_logger()
    provider = current_conversation_log_provider()
    if provider is None:
        return {"error": "review_work is only available during an agent turn."}
    model = load_verifier_model()
    if not model:
        return {
            "error": (
                "MODEL is not set in the .env file; there is no reviewer"
                " model to run. You did nothing wrong; tell the user."
            )
        }
    effort = load_verifier_effort()

    from ..conversation.session import VALID_THINKING_EFFORTS, create_model_client

    if effort is not None and effort not in VALID_THINKING_EFFORTS:
        return {
            "error": (
                f"VERIFIER_MODEL_EFFORT '{effort}' is invalid. Use one of:"
                f" {', '.join(VALID_THINKING_EFFORTS)} (or remove it from"
                " the .env file)."
            )
        }

    messages = provider()
    tail_chars = load_verify_log_tail_chars()
    serialized = redact_image_data(json.dumps(messages, ensure_ascii=False))
    log_tail = serialized[-tail_chars:]
    cost_sink = get_cost_sink()
    try:
        with create_model_client() as client:
            response = ask_question(
                client,
                model,
                build_verifier_messages(log_tail, summary),
                delay=0,
                response_format=None,
                effort=effort,
                # Each review is its own conversation: OpenCode Go's
                # required session header needs a stable id for it.
                session_id=f"syna-reviewer-{uuid.uuid4().hex[:12]}",
                usage_callback=(
                    lambda prompt_tokens, cached_tokens, cost: cost_sink(cost)
                )
                if cost_sink is not None
                else None,
                timeout_ms=2 * load_request_timeout_ms(),
                cancel_event=current_turn_cancel_event(),
            )
    except TurnCancelled:
        return {"error": "The verification request was cancelled."}
    except Exception as exc:
        logger.exception("Work verification request failed")
        return {"error": f"The verification request failed: {exc}"}
    return response.get("content") or ""
