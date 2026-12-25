"""Tests for Vercel AI Gateway and Token Pass support.

AI Gateway speaks the same OpenAI Chat Completions wire format as the
other providers, so these tests cover the endpoint-specific edges:
session affinity through the top-level session id, the shared reasoning
object, the Vercel catalog shape for context and image facts, Token Pass
error translation, and the cached Token Pass credits balance.
"""

import json
import sys
import time
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from syna.config import (
    DEFAULT_OPENROUTER_BASE_URL,
    DEFAULT_VERCEL_AI_GATEWAY_BASE_URL,
    is_vercel_ai_gateway_base_url,
    sticky_routing_fields,
)

VERCEL_URL = DEFAULT_VERCEL_AI_GATEWAY_BASE_URL

FAKE_RETRY_CONFIG = {
    "timeout_ms": 120000,
    "retry": {
        "strategy": "backoff",
        "initial_interval_ms": 1000,
        "max_interval_ms": 10000,
        "exponent": 1.5,
        "max_elapsed_time_ms": 30000,
        "retry_connection_errors": False,
    },
}


class FakeUsageDetails:
    def __init__(self, cached_tokens):
        self.cached_tokens = cached_tokens


class FakeUsage:
    def __init__(self, prompt_tokens, cached_tokens):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = 5
        self.prompt_tokens_details = FakeUsageDetails(cached_tokens)
        self.completion_tokens_details = None
        self.cost = 0.01


class FakeMessage:
    def __init__(self):
        self.content = "done"
        self.tool_calls = None
        self.refusal = None


class FakeChoice:
    def __init__(self, message):
        self.message = message
        self.finish_reason = "stop"


class FakeResponse:
    def __init__(self):
        self.choices = [FakeChoice(FakeMessage())]
        self.usage = FakeUsage(1000, 800)


class FakeChat:
    def __init__(self):
        self.requests = []
        self.chat = self

    def send(self, **request):
        self.requests.append(request)
        return FakeResponse()


class FakeHTTPError(Exception):
    """Mimics the OpenRouter SDK's typed HTTP errors."""

    def __init__(self, status_code, message="", body=""):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = body or message


class QuietLogger:
    """Absorbs the logger calls the error paths make."""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


class FakeHttpResponse:
    def __init__(self, status_code=200, payload=None, error=None):
        self.status_code = status_code
        self.payload = payload
        self.error = error

    def json(self):
        if self.error is not None:
            raise self.error
        return self.payload


def test_vercel_endpoint_classification():
    assert is_vercel_ai_gateway_base_url(VERCEL_URL)
    assert is_vercel_ai_gateway_base_url(VERCEL_URL + "/"), (
        "a trailing slash must not break the classification"
    )
    assert not is_vercel_ai_gateway_base_url(DEFAULT_OPENROUTER_BASE_URL), (
        "the OpenRouter default is not Vercel AI Gateway"
    )
    assert not is_vercel_ai_gateway_base_url(None), "an unset BASE_URL is not Vercel"
    assert not is_vercel_ai_gateway_base_url("http://localhost:11434/v1")


def test_sticky_routing_uses_session_id_on_vercel(monkeypatch):
    import syna.config as config_module

    monkeypatch.setattr(config_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    assert sticky_routing_fields("ses-1") == {"session_id": "ses-1"}, (
        "AI Gateway reads the top-level session id for session affinity"
    )
    assert sticky_routing_fields(None) == {}

    monkeypatch.setattr(
        config_module, "get_env", lambda: {"BASE_URL": VERCEL_URL + "/"}
    )
    assert sticky_routing_fields("ses-1") == {"session_id": "ses-1"}

    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": DEFAULT_OPENROUTER_BASE_URL},
    )
    assert sticky_routing_fields("ses-1") == {"session_id": "ses-1"}

    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": "http://localhost:11434/v1"},
    )
    assert sticky_routing_fields("ses-1") == {}


def test_vercel_accepts_reasoning_default_and_allegro_cap(monkeypatch):
    import syna.conversation.session as session_module

    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {"MODEL": "zai/glm-5.3-flash", "BASE_URL": VERCEL_URL},
    )
    assert session_module.load_thinking_effort() == "high", (
        "Vercel defaults to an effort every featured Token Pass model supports"
    )
    assert session_module.allegro_thinking_effort("high") == "low", (
        "Allegro caps effort on Vercel as it does on OpenRouter"
    )
    assert session_module.allegro_thinking_effort(None) is None

    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {
            "MODEL": "zai/glm-5.3-flash",
            "BASE_URL": "https://api.openai.com/v1",
        },
    )
    assert session_module.load_thinking_effort() is None, (
        "strict custom endpoints still omit the unset reasoning field"
    )


def test_verifier_effort_defaults_on_vercel(monkeypatch):
    import syna.capabilities.verification as verification_module

    monkeypatch.setattr(
        verification_module, "get_env", lambda: {"BASE_URL": VERCEL_URL}
    )
    assert verification_module.load_verifier_effort() == "high"

    monkeypatch.setattr(
        verification_module,
        "get_env",
        lambda: {"BASE_URL": "https://api.openai.com/v1"},
    )
    assert verification_module.load_verifier_effort() is None


def test_ask_question_sends_session_id_and_reasoning_on_vercel(monkeypatch):
    import syna.ask_utils as ask_utils_module
    import syna.config as config_module
    from syna.ask_utils import ask_question

    monkeypatch.setattr(config_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    monkeypatch.setattr(ask_utils_module, "load_config", dict)

    client = FakeChat()
    ask_question(
        client,
        "zai/glm-5.3-flash",
        [{"role": "user", "content": "hi"}],
        delay=0,
        effort="high",
        session_id="ses-1",
    )
    request = client.requests[0]
    assert request.get("session_id") == "ses-1", (
        "AI Gateway session affinity rides in the request body"
    )
    assert request.get("reasoning") == {"effort": "high"}
    assert request.get("http_headers") is None


def test_friendly_vercel_error_classification(monkeypatch):
    import syna.ask_utils as ask_utils_module
    from syna.ask_utils import friendly_vercel_gateway_error

    monkeypatch.setattr(ask_utils_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    assert "OPENROUTER_API_KEY" in friendly_vercel_gateway_error(
        FakeHTTPError(401, "Missing Authorization header")
    ), "a rejected key must point at the variable to fix"
    assert "credit" in friendly_vercel_gateway_error(
        FakeHTTPError(402, "No positive credit balance")
    )
    scoped = friendly_vercel_gateway_error(
        FakeHTTPError(
            403,
            body=json.dumps(
                {
                    "error": {
                        "type": "no_providers_available",
                        "message": (
                            "This API key is scoped to Vercel Token Pass and can"
                            " only be used with Token Pass models."
                        ),
                    }
                }
            ),
        )
    )
    assert "scoped" in scoped and "Token Pass" in scoped
    used_up = friendly_vercel_gateway_error(
        FakeHTTPError(
            403,
            "Your Vercel Token Pass credits are used up until your next billing cycle.",
        )
    )
    assert "used up" in used_up
    no_pass = friendly_vercel_gateway_error(
        FakeHTTPError(
            403,
            "This request requires an active Vercel Token Pass.",
        )
    )
    assert "no active Token Pass" in no_pass
    assert "refused" in friendly_vercel_gateway_error(FakeHTTPError(403, "forbidden"))
    window = friendly_vercel_gateway_error(
        FakeHTTPError(
            429,
            "Your Vercel Token Pass 5-hour limit is used up. Resets at 12:00 UTC.",
        )
    )
    assert "5-hour" in window
    assert "rate limit" in friendly_vercel_gateway_error(
        FakeHTTPError(429, "Too many requests")
    )
    assert friendly_vercel_gateway_error(FakeHTTPError(500, "boom")) is None
    assert friendly_vercel_gateway_error(RuntimeError("boom")) is None

    monkeypatch.setattr(ask_utils_module, "get_env", dict)
    assert friendly_vercel_gateway_error(FakeHTTPError(401, "bad key")) is None, (
        "non-Vercel endpoints keep their behavior unchanged"
    )


def test_ask_question_translates_vercel_errors(monkeypatch):
    import syna.ask_utils as ask_utils_module
    import syna.config as config_module
    from syna.ask_utils import ask_question

    class FailingChat:
        def __init__(self, error):
            self.chat = self
            self.error = error

        def send(self, **request):
            raise self.error

    original = FakeHTTPError(
        403,
        body=json.dumps(
            {
                "error": {
                    "type": "no_providers_available",
                    "message": (
                        "This API key is scoped to Vercel Token Pass and can"
                        " only be used with Token Pass models."
                    ),
                }
            }
        ),
    )
    monkeypatch.setattr(ask_utils_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    monkeypatch.setattr(config_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    monkeypatch.setattr(config_module, "load_config", dict)
    monkeypatch.setattr(ask_utils_module, "load_config", dict)
    monkeypatch.setattr(ask_utils_module, "get_logger", lambda: QuietLogger())
    try:
        ask_question(
            FailingChat(original),
            "zai/glm-5.3",
            [{"role": "user", "content": "hi"}],
            delay=0,
        )
    except RuntimeError as translated:
        assert "Token Pass" in str(translated)
        assert translated.__cause__ is original
    else:
        raise AssertionError("a Vercel Token Pass error must translate")


def test_setup_preset_offers_vercel():
    from syna import setup

    preset = setup.PROVIDERS["vercel"]
    assert preset["base_url"] == VERCEL_URL
    assert preset["keys_url"].startswith("https://vercel.com/")
    assert preset["model"] == "zai/glm-5.3-flash"
    assert preset["needs_key"] is True
    assert preset["key_prefix"] == "vck_"
    assert "stt_model" not in preset, "Vercel has no speech endpoints"
    assert "image_model" not in preset, "image generation stays OpenRouter-only"


def test_setup_translates_vercel_token_pass_errors():
    from syna.setup import _friendly_endpoint_error

    assert (
        _friendly_endpoint_error("Missing Authorization header")
        == "the API key, please review it and try again."
    )
    assert "API key" in _friendly_endpoint_error(
        "Authentication failed. Check that your Vercel credential is valid"
        ' and has access to AI Gateway. {"type":"authentication_error"}'
    )
    assert "Token Pass" in _friendly_endpoint_error(
        "This API key is scoped to Vercel Token Pass and can only be used"
        " with Token Pass models."
    )
    assert "Token Pass credit" in _friendly_endpoint_error(
        "Your Vercel Token Pass credits are used up until your next billing cycle."
    )
    assert "5-hour" in _friendly_endpoint_error(
        "Your Vercel Token Pass 5-hour limit is used up. Resets at 12:00 UTC."
    )


def test_vercel_model_facts_parsing(monkeypatch):
    import syna.conversation.session as session_module

    calls = []
    fixture = {
        "object": "list",
        "data": [
            {
                "id": "zai/glm-5.3-flash",
                "context_window": 1000000,
                "modalities": {"input": ["text", "image", "video"]},
            },
            {
                "id": "amazon/ergo-1.0",
                "context_window": 1048576,
                "modalities": {"input": ["text"]},
            },
            {
                "id": "no-context",
                "context_window": 0,
                "modalities": {"input": ["image"]},
            },
            {"id": "malformed", "context_window": True},
        ],
    }

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, headers, timeout))
        return FakeHttpResponse(payload=fixture)

    monkeypatch.setattr(session_module.httpx, "get", fake_get)
    monkeypatch.setattr(session_module, "load_base_url", lambda: VERCEL_URL)
    lengths, image_support = session_module._load_vercel_model_facts("vck_test")
    assert lengths == {
        "zai/glm-5.3-flash": 1000000,
        "amazon/ergo-1.0": 1048576,
    }, "context_window feeds the budget and bogus entries drop out"
    assert image_support == {
        "zai/glm-5.3-flash": True,
        "amazon/ergo-1.0": False,
        "no-context": True,
        "malformed": False,
    }, "bare image input modalities mark image support"
    url, headers, _timeout = calls[0]
    assert url == f"{VERCEL_URL}/models"
    assert headers["Authorization"] == "Bearer vck_test"
    assert headers["User-Agent"].startswith("syna/")

    def failing_get(url, headers=None, timeout=None):
        raise ConnectionError("down")

    monkeypatch.setattr(session_module.httpx, "get", failing_get)
    assert session_module._load_vercel_model_facts("vck_test") == ({}, {})

    def unauthorized_get(url, headers=None, timeout=None):
        return FakeHttpResponse(status_code=401)

    monkeypatch.setattr(session_module.httpx, "get", unauthorized_get)
    assert session_module._load_vercel_model_facts("vck_test") == ({}, {})


def test_context_fetch_covers_vercel(monkeypatch):
    import syna.conversation.session as session_module

    started = []

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            started.append(target)

        def start(self):
            pass

    monkeypatch.setattr(session_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(session_module, "_context_fetch_started", False)
    monkeypatch.setattr(session_module, "load_base_url", lambda: VERCEL_URL)
    session_module.ensure_context_fetch()
    assert len(started) == 1, "Vercel endpoints fetch the model catalog"


def test_fetch_vercel_token_pass_allowance_parses_and_fails_open(monkeypatch):
    import syna.conversation.session as session_module

    calls = []
    payload = {
        "balance": "95.50",
        "token_pass": {
            "remaining": "12.34",
            "resets_at": "2026-12-01T00:00:00.000Z",
            "window": {
                "limit": "4.00",
                "used": "1.00",
                "started_at": "2026-11-15T12:00:00.000Z",
                "resets_at": "2026-11-15T17:00:00.000Z",
            },
        },
        "total_used": "4.50",
    }
    monkeypatch.setattr(session_module, "load_base_url", lambda: VERCEL_URL)

    def ok_get(url, headers=None, timeout=None):
        calls.append((url, headers, timeout))
        return FakeHttpResponse(payload=payload)

    monkeypatch.setattr(session_module.httpx, "get", ok_get)
    definitive, allowance = session_module._fetch_vercel_token_pass_allowance(
        "vck_test"
    )
    assert definitive is True
    assert allowance == {
        "label": "Token Pass",
        "remaining": 12.34,
        "resets_at": "2026-12-01T00:00:00.000Z",
        "window_percent": 25.0,
        "window_resets_at": "2026-11-15T17:00:00.000Z",
    }
    url, headers, _timeout = calls[0]
    assert url == f"{VERCEL_URL}/credits"
    assert headers["Authorization"] == "Bearer vck_test"
    assert headers["User-Agent"].startswith("syna/")

    def no_pass_get(url, headers=None, timeout=None):
        return FakeHttpResponse(payload={"token_pass": None})

    monkeypatch.setattr(session_module.httpx, "get", no_pass_get)
    assert session_module._fetch_vercel_token_pass_allowance("vck_test") == (
        True,
        None,
    ), "an explicit no-pass response is definitive and clears the allowance"

    def no_window_get(url, headers=None, timeout=None):
        return FakeHttpResponse(
            payload={
                "token_pass": {
                    "remaining": "5",
                    "resets_at": "2026-12-01T00:00:00.000Z",
                    "window": None,
                }
            }
        )

    monkeypatch.setattr(session_module.httpx, "get", no_window_get)
    definitive, allowance = session_module._fetch_vercel_token_pass_allowance(
        "vck_test"
    )
    assert definitive is True
    assert allowance == {
        "label": "Token Pass",
        "remaining": 5.0,
        "resets_at": "2026-12-01T00:00:00.000Z",
    }

    for bad_remaining in (None, "not-a-number", "-1", "nan"):

        def bad_get(url, headers=None, timeout=None, value=bad_remaining):
            return FakeHttpResponse(
                payload={
                    "token_pass": {
                        "remaining": value,
                        "resets_at": "2026-12-01T00:00:00.000Z",
                    }
                }
            )

        monkeypatch.setattr(session_module.httpx, "get", bad_get)
        assert session_module._fetch_vercel_token_pass_allowance("vck_test") == (
            False,
            None,
        )

    def unauthorized_get(url, headers=None, timeout=None):
        return FakeHttpResponse(status_code=401)

    monkeypatch.setattr(session_module.httpx, "get", unauthorized_get)
    assert session_module._fetch_vercel_token_pass_allowance("bad") == (False, None)

    def raising_get(url, headers=None, timeout=None):
        raise ConnectionError("down")

    monkeypatch.setattr(session_module.httpx, "get", raising_get)
    assert session_module._fetch_vercel_token_pass_allowance("bad") == (False, None)


def test_load_vercel_allowance_skips_off_vercel_and_caches(monkeypatch):
    import syna.conversation.session as session_module

    monkeypatch.setattr(session_module, "is_vercel_ai_gateway", lambda: False)

    def exploding_get(url, headers=None, timeout=None):
        raise AssertionError("off Vercel nothing may be fetched")

    monkeypatch.setattr(session_module.httpx, "get", exploding_get)
    assert session_module.load_vercel_token_pass_allowance() is None

    monkeypatch.setattr(session_module, "is_vercel_ai_gateway", lambda: True)
    fresh = {
        "label": "Token Pass",
        "remaining": 12.34,
        "resets_at": "2026-12-01T00:00:00.000Z",
    }
    monkeypatch.setattr(session_module, "_vercel_allowance_cache", fresh)
    monkeypatch.setattr(
        session_module, "_vercel_allowance_fetched_at", time.monotonic()
    )
    monkeypatch.setattr(session_module, "get_env", lambda: {"X": "y"})

    def exploding_fetch(api_key):
        raise AssertionError("a fresh reading must not refetch within the TTL")

    monkeypatch.setattr(
        session_module, "_fetch_vercel_token_pass_allowance", exploding_fetch
    )
    assert session_module.load_vercel_token_pass_allowance() is fresh, (
        "within the TTL the cached reading is served"
    )

    monkeypatch.setattr(session_module, "_vercel_allowance_cache", None)
    monkeypatch.setattr(
        session_module,
        "_vercel_allowance_fetched_at",
        time.monotonic() - 2 * session_module.VERCEL_ALLOWANCE_TTL_S,
    )
    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {"OPENROUTER_API_KEY": "vck_test"},
    )
    monkeypatch.setattr(
        session_module,
        "_fetch_vercel_token_pass_allowance",
        lambda api_key: (True, fresh),
    )
    assert session_module.load_vercel_token_pass_allowance() == fresh

    monkeypatch.setattr(
        session_module,
        "_vercel_allowance_fetched_at",
        time.monotonic() - 2 * session_module.VERCEL_ALLOWANCE_TTL_S,
    )
    monkeypatch.setattr(
        session_module,
        "_fetch_vercel_token_pass_allowance",
        lambda api_key: (False, None),
    )
    assert session_module.load_vercel_token_pass_allowance() == fresh, (
        "a transient fetch failure keeps the last successful reading"
    )

    monkeypatch.setattr(
        session_module,
        "_vercel_allowance_fetched_at",
        time.monotonic() - 2 * session_module.VERCEL_ALLOWANCE_TTL_S,
    )
    monkeypatch.setattr(
        session_module,
        "_fetch_vercel_token_pass_allowance",
        lambda api_key: (True, None),
    )
    assert session_module.load_vercel_token_pass_allowance() is None, (
        "an explicit no-pass answer clears the previous allowance"
    )

    monkeypatch.setattr(session_module, "_vercel_allowance_cache", None)
    monkeypatch.setattr(
        session_module, "_vercel_allowance_fetched_at", time.monotonic()
    )
    monkeypatch.setattr(
        session_module,
        "_fetch_vercel_token_pass_allowance",
        exploding_fetch,
    )
    assert session_module.load_vercel_token_pass_allowance() is None, (
        "a cached empty reading is returned without another fetch"
    )


def test_usage_event_carries_token_pass_allowance_on_vercel(monkeypatch):
    import syna.conversation.session as session_module
    from syna.conversation.session import AgentSession

    events = []
    session = AgentSession(
        session_id="vercel-allowance-event-test",
        on_event=lambda event: events.append(event),
    )
    allowance = {
        "label": "Token Pass",
        "remaining": 12.34,
        "resets_at": "2026-12-01T00:00:00.000Z",
    }
    monkeypatch.setattr(session_module, "is_opencode_go", lambda: False)
    monkeypatch.setattr(session_module, "is_vercel_ai_gateway", lambda: True)
    monkeypatch.setattr(
        session_module,
        "load_vercel_token_pass_allowance",
        lambda: allowance,
    )
    monkeypatch.setattr(
        session_module, "resolved_context_window_for", lambda model: 1000000
    )
    session._record_main_usage(500, 0, 0.02)
    usage_events = [event for event in events if event["type"] == "usage"]
    assert usage_events and usage_events[0]["allowance"] == allowance, (
        "on Vercel the usage event carries the Token Pass credit balance"
    )
    assert usage_events[0]["cost"] == 0.02
    assert usage_events[0]["context_window"] == 1000000

    monkeypatch.setattr(session_module, "is_vercel_ai_gateway", lambda: False)
    session._record_main_usage(600, 0, 0.03)
    latest = [event for event in events if event["type"] == "usage"][-1]
    assert "allowance" not in latest, "off Vercel the event keeps the usual shape"


def test_vercel_chat_response_parses_cost_and_missing_fingerprint():
    from openrouter import components
    from openrouter.utils.unmarshal_json_response import unmarshal_json_response

    import syna.conversation.session  # noqa: F401  (applies the shim)
    from syna.ask_utils import _usage_cost

    body = json.dumps(
        {
            "id": "gen_01ARZ3NDEKTSV4RRFFQ69G5FAV",
            "object": "chat.completion",
            "created": 1,
            "model": "zai/glm-5.3-flash",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "logprobs": None,
                    "message": {
                        "role": "assistant",
                        "content": "ok",
                        "reasoning_content": None,
                        "tool_calls": None,
                        "refusal": None,
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 19,
                "completion_tokens": 3,
                "total_tokens": 22,
                "prompt_tokens_details": {"cached_tokens": 12},
                "cost": 0.00123,
                "market_cost": 0.0015,
            },
            "provider_metadata": {
                "gateway": {
                    "routing": {"finalProvider": "token-pass"},
                    "cost": "0.00123",
                }
            },
        }
    )

    class FakeWireResponse:
        status_code = 200
        text = ""
        headers: ClassVar[dict] = {}

    result = unmarshal_json_response(components.ChatResult, FakeWireResponse(), body)
    assert result.model == "zai/glm-5.3-flash"
    assert result.choices[0].message.content == "ok"
    assert result.system_fingerprint is None
    assert result.usage.prompt_tokens_details.cached_tokens == 12
    assert _usage_cost(result.usage) == 0.00123, (
        "Vercel reports usage.cost as a number the SDK preserves"
    )


def test_create_model_client_names_the_agent_on_vercel(monkeypatch):
    import syna.conversation.session as session_module
    from syna.conversation.session import create_model_client

    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {"OPENROUTER_API_KEY": "vck_test", "BASE_URL": VERCEL_URL},
    )
    monkeypatch.setattr(session_module, "load_config", lambda: FAKE_RETRY_CONFIG)
    client = create_model_client()
    assert client.sdk_configuration.user_agent.startswith("syna/")
    assert "speakeasy" not in client.sdk_configuration.user_agent


def test_vercel_default_model_fallback(monkeypatch):
    import syna.conversation.session as session_module
    from syna.capabilities import verification as verification_module
    from syna.config import (
        DEFAULT_MODEL,
        DEFAULT_VERCEL_MODEL,
        default_model_for_base_url,
    )

    assert default_model_for_base_url(VERCEL_URL) == DEFAULT_VERCEL_MODEL
    assert default_model_for_base_url(DEFAULT_OPENROUTER_BASE_URL) == DEFAULT_MODEL

    monkeypatch.setattr(
        session_module, "get_env", lambda: {"BASE_URL": VERCEL_URL, "MODEL": ""}
    )
    assert session_module.AgentSession._require_model(object()) == DEFAULT_VERCEL_MODEL
    monkeypatch.setattr(
        verification_module,
        "get_env",
        lambda: {"BASE_URL": VERCEL_URL, "MODEL": ""},
    )
    assert verification_module.load_verifier_model() == DEFAULT_VERCEL_MODEL


def test_real_response_validation_error_is_translated(monkeypatch):
    import httpx
    from openrouter.errors.responsevalidationerror import ResponseValidationError

    import syna.ask_utils as ask_utils_module
    from syna.setup import _endpoint_error_raw, _friendly_endpoint_error

    monkeypatch.setattr(ask_utils_module, "get_env", lambda: {"BASE_URL": VERCEL_URL})
    body = json.dumps(
        {
            "error": {
                "type": "rate_limit_exceeded",
                "message": "Your Vercel Token Pass 5-hour limit is used up.",
            }
        }
    )
    response = httpx.Response(
        429,
        request=httpx.Request("POST", f"{VERCEL_URL}/chat/completions"),
        text=body,
    )
    error = ResponseValidationError(
        "response validation failed", response, ValueError("missing field"), body=body
    )
    friendly = ask_utils_module.friendly_vercel_gateway_error(error)
    assert friendly is not None and "5-hour" in friendly, (
        "the real SDK validation error still exposes status and body"
    )
    assert _endpoint_error_raw(error) == body
    assert "5-hour" in _friendly_endpoint_error(_endpoint_error_raw(error))


def test_setup_config_accepts_vercel_preset(monkeypatch):
    import asyncio

    from syna import server

    captured = {}
    monkeypatch.setattr(server, "dotenv_values", lambda _: {})
    monkeypatch.setattr(
        server.setup,
        "write_env_file",
        lambda updates: captured.update(updates) or "stub-path",
    )
    request = server.SetupConfigRequest(
        provider="vercel", api_key="vck_test", model="zai/glm-5.3-flash"
    )
    result = asyncio.run(server.save_setup_config(request))
    assert result["status"] == "ok"
    assert captured["BASE_URL"] == VERCEL_URL
    assert captured["OPENROUTER_API_KEY"] == "vck_test"
    assert captured["MODEL"] == "zai/glm-5.3-flash"

    bad = server.SetupConfigRequest(
        provider="vercel", api_key="wrong", model="zai/glm-5.3-flash"
    )
    try:
        asyncio.run(server.save_setup_config(bad))
    except server.HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("a Vercel key without the vck_ prefix must be rejected")


def test_settings_reports_vercel_defaults(monkeypatch):
    from syna import server
    from syna.config import DEFAULT_VERCEL_MODEL

    monkeypatch.setattr(server, "dotenv_values", lambda _: {"BASE_URL": VERCEL_URL})
    settings = server.get_settings()
    assert settings["env"]["provider"] == "vercel"
    assert settings["env"]["thinking_effort"] == "high"
    assert settings["defaults"]["thinking_effort"] == "high"
    assert settings["defaults"]["model"] == DEFAULT_VERCEL_MODEL


def main():
    from _runner import run_suite

    run_suite(
        [
            test_vercel_endpoint_classification,
            test_sticky_routing_uses_session_id_on_vercel,
            test_vercel_accepts_reasoning_default_and_allegro_cap,
            test_verifier_effort_defaults_on_vercel,
            test_ask_question_sends_session_id_and_reasoning_on_vercel,
            test_friendly_vercel_error_classification,
            test_ask_question_translates_vercel_errors,
            test_setup_preset_offers_vercel,
            test_setup_translates_vercel_token_pass_errors,
            test_vercel_model_facts_parsing,
            test_context_fetch_covers_vercel,
            test_fetch_vercel_token_pass_allowance_parses_and_fails_open,
            test_load_vercel_allowance_skips_off_vercel_and_caches,
            test_usage_event_carries_token_pass_allowance_on_vercel,
            test_vercel_chat_response_parses_cost_and_missing_fingerprint,
            test_create_model_client_names_the_agent_on_vercel,
            test_vercel_default_model_fallback,
            test_real_response_validation_error_is_translated,
            test_setup_config_accepts_vercel_preset,
            test_settings_reports_vercel_defaults,
        ]
    )


if __name__ == "__main__":
    main()
