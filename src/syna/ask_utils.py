"""CLI helpers and model request plumbing."""

import json
import os
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path

import httpx

from .config import (
    cache_control_fields,
    get_env,
    get_logger,
    is_opencode_go_base_url,
    is_vercel_ai_gateway_base_url,
    load_config,
    opencode_session_headers,
    sticky_routing_fields,
)
from .protocol.images import redact_image_data

EMPTY_RESPONSE_MAX_ATTEMPTS = 3
DEFAULT_MAX_OUTPUT_TOKENS = 16384

# Retries for network-class transport failures on the model request
# itself (provider stall, dropped connection). The requests are not
# streamed, so nothing arrives until the provider has generated the
# whole response; a response that simply takes longer than the read
# timeout looks identical to a dead connection and today kills the
# turn. Two retries with a growing pause cover the transient case;
# provider rate limiting and server errors answer with status codes
# the SDK's own retry already handles and stay out of this path.
REQUEST_RETRIES = 2
REQUEST_RETRY_DELAYS_S = (5, 15)

# Message keys the chat API understands. Message dicts also carry
# harness bookkeeping (image_tokens and image_path on inspect_image
# attachments) that must never reach the wire: strict OpenAI-compatible
# endpoints can reject unknown message fields, and internal state does
# not belong in provider logs.
_REQUEST_MESSAGE_KEYS = ("role", "content", "tool_calls", "tool_call_id", "name")


def _request_messages(messages) -> list[dict]:
    """Copy messages for the wire, dropping harness-internal keys."""
    return [
        {key: value for key, value in message.items() if key in _REQUEST_MESSAGE_KEYS}
        for message in messages
    ]


class ReplyRejected(Exception):
    """Raised when an assistant reply is rejected by the pre-history acceptance gate."""

    def __init__(self, reason: str, raw_content: str):
        super().__init__(reason)
        self.reason = reason
        self.raw_content = raw_content


class TurnCancelled(Exception):
    """Raised when the current agent turn is cancelled.

    Lives here, next to the model-request plumbing, so the transport
    retry can unwind a turn mid-request without importing the session
    module (which imports this one).
    """


def show_welcome():
    """Display the welcome header and available interactive commands."""
    from .conversation.commands import get_command_help
    from .runtime import is_unleashed

    print()
    if is_unleashed():
        print("Welcome to Syna, running directly on the host.")
        print("  ! Tools have direct host access; no container isolation is active.")
    else:
        print("Welcome to Syna, the AI agent with a pod.")
    print(get_command_help())
    print()


def _content_text(content) -> str:
    """Flatten chat content (string or list of content parts) into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for item in content:
        if isinstance(item, dict):
            parts.append(item.get("text") or "")
        else:
            parts.append(getattr(item, "text", None) or "")
    return "".join(parts)


def _write_dump(dump_path: Path | None, payload: dict) -> None:
    """Atomically persist 'payload' to the session dump file.

    Image data URLs from `inspect_image` attachments are redacted to
    size placeholders: a megabyte of base64 per image would make the
    dump unreadable without adding diagnostic value.
    """
    if dump_path is None:
        return
    try:
        serialized = redact_image_data(json.dumps(payload))
        tmp_path = dump_path.parent / (dump_path.name + ".tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        os.replace(tmp_path, dump_path)
    except Exception:
        get_logger().warning(
            "Failed to write session dump to %s", dump_path, exc_info=True
        )


def _usage_cost(usage) -> float | None:
    """Extract a response's cost when the endpoint reports one.

    OpenRouter and Vercel AI Gateway report `usage.cost` per response;
    other endpoints leave it unset. The Speakeasy client models absent
    fields with an UNSET sentinel rather than None, so anything that is
    not a real number becomes None. OpenCode Go reports 0 for usage
    within its allowance; the meters live on the usage endpoint instead.
    """
    cost = getattr(usage, "cost", None)
    return cost if isinstance(cost, (int, float)) else None


def _looks_like_http_error(exc) -> bool:
    """Whether an exception carries an HTTP error response's shape.

    The Speakeasy client raises typed errors with `status_code`,
    `message`, and the raw `body`; duck-typing keeps the classifier
    testable and open to compatible exception shapes.
    """
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and not isinstance(status, bool)


def friendly_go_error(exc) -> str | None:
    """Map a Go endpoint's HTTP error to a short actionable message.

    Returns None for anything that does not look like an HTTP error,
    does not match a known Go failure, or when the configured endpoint
    is not Go: unknown errors keep their raw message and non-Go
    endpoints keep their behavior unchanged. The raw detail stays on
    the original exception for the log.
    """
    if not _looks_like_http_error(exc):
        return None
    if not is_opencode_go_base_url(get_env().get("BASE_URL")):
        return None
    status = exc.status_code
    detail = str(getattr(exc, "body", "") or getattr(exc, "message", "") or "")
    lowered = detail.lower()
    if status == 401:
        return (
            "The endpoint rejected the API key. Check OPENROUTER_API_KEY"
            f" in the .env file. ({detail or 'invalid credential'})"
        )
    if status == 403:
        if "entitlementerror" in lowered or "subscription" in lowered:
            return (
                "OpenCode Go subscription required. Subscribe in the"
                " OpenCode console (https://opencode.ai/console) or"
                " switch to another endpoint."
            )
        if "free" in lowered and "model" in lowered:
            return (
                "Free models are only callable from inside OpenCode."
                " Use a paid model or a Go subscription."
            )
        return f"The endpoint refused the request (HTTP 403): {detail}"
    if status == 429:
        return (
            "The Go allowance is reached. Wait for the reset or turn on"
            " Extra Usage in the OpenCode console."
        )
    return None


def friendly_vercel_gateway_error(exc) -> str | None:
    """Map a Vercel AI Gateway HTTP error to a short actionable message.

    Returns None when the exception is not an HTTP error, the configured
    endpoint is not Vercel AI Gateway, or the failure has no known
    actionable shape. Covers the Token Pass-scoped key outcomes: a 403
    for exhausted credit, non-featured models, or a team without an
    active pass, and the 5-hour window 429.
    """
    if not _looks_like_http_error(exc):
        return None
    if not is_vercel_ai_gateway_base_url(get_env().get("BASE_URL")):
        return None
    status = exc.status_code
    detail = str(getattr(exc, "body", "") or getattr(exc, "message", "") or "")
    lowered = detail.lower()
    if status == 401:
        return (
            "The endpoint rejected the API key. Check OPENROUTER_API_KEY"
            f" in the .env file. ({detail or 'invalid credential'})"
        )
    if status == 402:
        return (
            "Vercel AI Gateway has no credit for this request. Add AI Gateway"
            " credits in the Vercel dashboard or use a Token Pass-scoped key"
            " with a featured Token Pass model."
        )
    if status == 403:
        if (
            "credits are used up until your next billing cycle" in lowered
            or "token pass credits are used up" in lowered
        ):
            return (
                "The Vercel Token Pass credit for this billing period is used up."
                " Wait for the reset or switch to a standard AI Gateway key."
            )
        if (
            "scoped to vercel token pass" in lowered
            or "only be used with token pass models" in lowered
        ):
            return (
                "This API key is scoped to Vercel Token Pass, which only covers"
                " featured Token Pass models. Use a featured model or a standard"
                " AI Gateway key."
            )
        if "requires an active vercel token pass" in lowered:
            return (
                "This Vercel AI Gateway key's team has no active Token Pass."
                " Subscribe in the Vercel dashboard or use a standard key."
            )
        return f"The endpoint refused the request (HTTP 403): {detail}"
    if status == 429:
        if "token pass" in lowered and (
            "5-hour" in lowered or "window limit" in lowered
        ):
            return (
                "The Vercel Token Pass 5-hour window limit is used up."
                f" Wait for the reset or upgrade to Token Pass Plus. ({detail})"
            )
        return (
            f"The Vercel AI Gateway rate limit was reached. Wait and retry. ({detail})"
        )
    return None


def _log_response_meta(logger, response, attempt: int) -> None:
    """Log finish reason and the reasoning/completion token split of a reply."""
    choice = response.choices[0]
    parts = [f"attempt={attempt}", f"finish_reason={choice.finish_reason!r}"]
    usage = getattr(response, "usage", None)
    if usage is not None:
        details = getattr(usage, "completion_tokens_details", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None)
        completion_tokens = getattr(usage, "completion_tokens", None)
        reasoning_tokens = getattr(details, "reasoning_tokens", None)
        cached_tokens = getattr(prompt_details, "cached_tokens", None)
        parts.append(
            f"tokens(prompt={prompt_tokens}, completion={completion_tokens},"
            f" reasoning={reasoning_tokens}, cached={cached_tokens})"
        )
    logger.info("Model response meta: %s", ", ".join(parts))


def _send_with_retries(client, request, headers, timeout_ms, logger, cancel_event=None):
    """Send one chat request, retrying network-class transport failures.

    Two retries with a growing pause; the final transport error is
    re-raised for the caller's normal error handling. Retries the
    request as-is: the wire copy in `request` is unchanged between
    attempts, and usage accounting only sees attempts that returned.

    A cancel event makes the retry stop early: a set event between
    attempts raises `TurnCancelled` instead of sending again, and the
    pause is an `Event.wait`, so a Stop pressed during a stalled
    request ends the turn within one pause instead of after every
    retry. None keeps the retry unconditional (CLI paths without a
    session).
    """
    for retry in range(REQUEST_RETRIES + 1):
        try:
            if timeout_ms is not None:
                return client.chat.send(
                    **request, http_headers=headers or None, timeout_ms=timeout_ms
                )
            return client.chat.send(**request, http_headers=headers or None)
        except httpx.TransportError as exc:
            _abort_if_cancelled(cancel_event)
            if retry == REQUEST_RETRIES:
                raise
            pause = REQUEST_RETRY_DELAYS_S[retry]
            logger.warning(
                "Model request hit a transport error (%s); retrying in %ds",
                exc,
                pause,
            )
            if cancel_event is None:
                time.sleep(pause)
            else:
                cancel_event.wait(pause)
            _abort_if_cancelled(cancel_event)


def _abort_if_cancelled(cancel_event) -> None:
    """Raise TurnCancelled when the given cancel event has been set."""
    if cancel_event is not None and cancel_event.is_set():
        raise TurnCancelled()


def ask_question(
    client,
    model,
    messages,
    delay=1,
    effort=None,
    dump_path=None,
    response_format: dict | None = None,
    accept_reply: Callable[[str], str | None] | None = None,
    session_id: str | None = None,
    tools: list[dict] | None = None,
    tool_choice: str | dict | None = None,
    usage_callback: Callable[[int | None, int | None, float | None], None]
    | None = None,
    timeout_ms: int | None = None,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Send conversation messages to the model and record its response.

    Parameters:
        client: OpenRouter or compatible chat client.
        model: Identifier of the target LLM.
        messages: Conversation history list of role/content dicts.
        delay: Seconds to pause before making the request.
        effort: Optional reasoning effort parameter for reasoning models.
        dump_path: Optional path for diagnostic request dumps.
        response_format: Structured output format dict, or None for unconstrained output.
        accept_reply: Optional callable receiving serialized content and tool calls.
            Returning a non-None string rejects the response and raises ReplyRejected.
        session_id: Optional session id. It pins provider sticky routing
            for the conversation so provider-side prompt caches stay warm
            across requests. The concrete request fields are chosen per
            endpoint family by `sticky_routing_fields` (session_id on
            OpenRouter and Vercel AI Gateway, prompt_cache_key on OpenAI,
            nothing elsewhere); on OpenCode Go the same id rides in the
            required `x-opencode-session` header instead
            (`opencode_session_headers`).
        tools: Optional list of tool schema dictionaries.
        tool_choice: Optional tool choice setting ('auto', 'none', or specific tool).
        usage_callback: Optional callable receiving (prompt_tokens,
            cached_tokens, cost) of every response, including retried
            attempts, for session-level usage accounting. Cost is None
            when the endpoint does not report one.
        timeout_ms: Optional per-request timeout override in
            milliseconds. None uses the client's configured timeout.
        cancel_event: Optional threading.Event for the session's
            cancellation state. Set between retry attempts, the request
            aborts with TurnCancelled instead of being re-sent, and the
            retry pauses end early. None retries unconditionally.

    Returns:
        The assistant message dictionary appended to history.
    """
    logger = get_logger()
    try:
        for attempt in range(1, EMPTY_RESPONSE_MAX_ATTEMPTS + 1):
            time.sleep(delay)
            request = {
                "model": model,
                "messages": _request_messages(messages),
                "max_tokens": load_config().get(
                    "max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS
                ),
            }
            if response_format is not None:
                request["response_format"] = response_format
            if tools is not None:
                request["tools"] = tools
            if tool_choice is not None:
                request["tool_choice"] = tool_choice
            if effort:
                request["reasoning"] = {"effort": effort}
            request.update(sticky_routing_fields(session_id))
            request.update(cache_control_fields(model))
            headers = opencode_session_headers(session_id)
            _write_dump(dump_path, request)
            response = _send_with_retries(
                client, request, headers, timeout_ms, logger, cancel_event
            )
            _log_response_meta(logger, response, attempt)
            if usage_callback is not None:
                usage = getattr(response, "usage", None)
                if usage is not None:
                    usage_callback(
                        getattr(usage, "prompt_tokens", None),
                        getattr(
                            getattr(usage, "prompt_tokens_details", None),
                            "cached_tokens",
                            None,
                        ),
                        _usage_cost(usage),
                    )
            message = response.choices[0].message
            if message.refusal:
                raise RuntimeError(f"Model refused to respond: {message.refusal}")

            content = _content_text(message.content)
            raw_tool_calls = getattr(message, "tool_calls", None)

            formatted_tool_calls: list[dict] = []
            if raw_tool_calls:
                for index, tc in enumerate(raw_tool_calls, start=1):
                    if isinstance(tc, dict):
                        call = dict(tc)
                    else:
                        fn = getattr(tc, "function", None)
                        fn_name = getattr(fn, "name", "") if fn else ""
                        fn_args = getattr(fn, "arguments", "") if fn else ""
                        tc_id = getattr(tc, "id", "")
                        tc_type = getattr(tc, "type", "function")
                        call = {
                            "id": tc_id,
                            "type": tc_type,
                            "function": {
                                "name": fn_name,
                                "arguments": fn_args,
                            },
                        }
                    if not call.get("id"):
                        call["id"] = f"synthesized_{index:04d}"
                    formatted_tool_calls.append(call)

            if content or formatted_tool_calls:
                text_to_check = content or ""
                if formatted_tool_calls:
                    text_to_check = (
                        text_to_check + " " + json.dumps(formatted_tool_calls)
                    ).strip()

                if accept_reply is not None:
                    rejection_reason = accept_reply(text_to_check)
                    if rejection_reason is not None:
                        logger.warning("Assistant reply rejected: %s", rejection_reason)
                        raise ReplyRejected(rejection_reason, text_to_check)

                msg: dict = {
                    "role": "assistant",
                    "content": content if content else None,
                }
                if formatted_tool_calls:
                    msg["tool_calls"] = formatted_tool_calls
                finish_reason = response.choices[0].finish_reason
                completion_tokens = getattr(
                    getattr(response, "usage", None), "completion_tokens", None
                )
                if finish_reason in ("length", "max_tokens") or (
                    isinstance(completion_tokens, int)
                    and completion_tokens >= request["max_tokens"]
                ):
                    # Harness bookkeeping: the reply was cut off mid-stream.
                    # Providers neither agree on the truncation reason
                    # ("length", "max_tokens") nor reliably report one for
                    # truncated tool-call batches (OpenRouter still says
                    # "tool_calls"), so the token count is the fallback
                    # signal. The wire allowlist keeps this key off the
                    # provider.
                    msg["_capped"] = True

                messages.append(msg)
                # Keep the wire copy in step so the post-response dump
                # still captures the reply (it re-serializes `request`).
                request["messages"].append(msg)
                logger.info(str(msg))
                _write_dump(dump_path, request)
                return msg

            logger.warning(
                "Empty model response (attempt %d of %d, finish_reason=%r)",
                attempt,
                EMPTY_RESPONSE_MAX_ATTEMPTS,
                response.choices[0].finish_reason,
            )
    except ReplyRejected:
        raise
    except Exception as exc:
        friendly = friendly_go_error(exc) or friendly_vercel_gateway_error(exc)
        if friendly is not None:
            logger.exception("Model request failed")
            print(f"\n  ! ({friendly})")
            raise RuntimeError(friendly) from exc
        logger.exception("Failed to get model response")
        print(f"\n  ! (Error communicating with model: {exc})")
        traceback.print_exc()
        raise

    error = RuntimeError(
        f"Model returned no usable content after {EMPTY_RESPONSE_MAX_ATTEMPTS} attempts"
    )
    logger.error("Failed to get model response: %s", error)
    print(f"\n  ! (Error communicating with model: {error})")
    raise error
