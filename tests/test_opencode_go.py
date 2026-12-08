"""Tests for OpenCode Go support: endpoint classification, the required
session header, the agent user agent, error translation, the model-facts
and allowance fetches, and the usage event's allowance field.

Go speaks the OpenAI wire format, so most of the stack is endpoint-
agnostic; these tests cover the Go-specific edges: the
`x-opencode-session` header Go requires on chat traffic, the syna/<ver>
user agent, the Go-shaped models list (`limit.context`,
`modalities.input`), and the usage meters reduced to the binding one.
"""

import json
import sys
import time
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from syna.config import (
    DEFAULT_OPENCODE_GO_BASE_URL,
    DEFAULT_OPENROUTER_BASE_URL,
    is_opencode_go_base_url,
    opencode_session_headers,
    sticky_routing_fields,
)

GO_URL = DEFAULT_OPENCODE_GO_BASE_URL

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


def test_go_endpoint_classification():
    assert is_opencode_go_base_url(GO_URL)
    assert is_opencode_go_base_url(GO_URL + "/"), (
        "a trailing slash must not break the classification"
    )
    assert not is_opencode_go_base_url(DEFAULT_OPENROUTER_BASE_URL), (
        "the OpenRouter default is not Go"
    )
    assert not is_opencode_go_base_url(None), "an unset BASE_URL is not Go"
    assert not is_opencode_go_base_url("http://localhost:11434/v1")


def test_session_header_by_endpoint_family(monkeypatch):
    import syna.config as config_module

    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": GO_URL},
    )
    assert opencode_session_headers("ses-1") == {"x-opencode-session": "ses-1"}, (
        "Go chat traffic carries the required session header"
    )
    assert opencode_session_headers(None) == {}, "no session id, no header"
    assert opencode_session_headers("") == {}

    monkeypatch.setattr(config_module, "get_env", dict)
    assert opencode_session_headers("ses-1") == {}, (
        "OpenRouter routes with body fields, not headers"
    )
    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": "http://localhost:11434/v1"},
    )
    assert opencode_session_headers("ses-1") == {}


def test_sticky_routing_fields_stay_absent_on_go(monkeypatch):
    import syna.config as config_module

    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": GO_URL},
    )
    assert sticky_routing_fields("ses-1") == {}, (
        "unknown body fields risk a 400 on strict endpoints; Go routes"
        " through the session header instead"
    )


class FakeUsageDetails:
    def __init__(self, cached_tokens):
        self.cached_tokens = cached_tokens


class FakeUsage:
    def __init__(self, prompt_tokens, cached_tokens):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = 5
        self.prompt_tokens_details = FakeUsageDetails(cached_tokens)
        self.completion_tokens_details = None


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


def test_ask_question_sends_session_header_on_go(monkeypatch):
    import syna.config as config_module
    from syna.ask_utils import ask_question

    monkeypatch.setattr(
        config_module,
        "get_env",
        lambda: {"BASE_URL": GO_URL},
    )
    monkeypatch.setattr(config_module, "load_config", dict)

    client = FakeChat()
    ask_question(
        client,
        "glm-5.3-flash",
        [{"role": "user", "content": "hi"}],
        delay=0,
        session_id="ses-1",
    )
    request = client.requests[0]
    assert request.get("http_headers") == {"x-opencode-session": "ses-1"}, (
        "the Go session header rides on the HTTP layer, not the body"
    )
    assert "session_id" not in request and "prompt_cache_key" not in request, (
        "Go's request body stays byte-clean of routing fields"
    )

    monkeypatch.setattr(config_module, "get_env", dict)
    client = FakeChat()
    ask_question(
        client,
        "test-model",
        [{"role": "user", "content": "hi"}],
        delay=0,
        session_id="ses-1",
    )
    assert client.requests[0].get("http_headers") is None, (
        "other endpoint families never receive the header"
    )


class FakeHTTPError(Exception):
    """Mimics the Speakeasy client's typed HTTP errors."""

    def __init__(self, status_code, message="", body=""):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = body or message


def test_friendly_go_error_classification(monkeypatch):
    import syna.ask_utils as ask_utils_module
    from syna.ask_utils import friendly_go_error

    monkeypatch.setattr(
        ask_utils_module,
        "get_env",
        lambda: {"BASE_URL": GO_URL},
    )
    assert "OPENROUTER_API_KEY" in friendly_go_error(
        FakeHTTPError(401, "Invalid credential")
    ), "a rejected key must point at the variable to fix"
    assert "Subscribe" in friendly_go_error(
        FakeHTTPError(
            403,
            body=json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "EntitlementError",
                        "message": "OpenCode Go subscription required.",
                    },
                }
            ),
        )
    ), "a missing subscription must name the console"
    assert "paid model" in friendly_go_error(
        FakeHTTPError(403, "Free models are only available within OpenCode")
    )
    assert friendly_go_error(FakeHTTPError(403, "forbidden")) is not None, (
        "any other 403 still gets the refused-request framing"
    )
    assert "Extra Usage" in friendly_go_error(FakeHTTPError(429, "rate limited"))
    assert (
        friendly_go_error(
            FakeHTTPError(
                400,
                "This OpenCode Go model is hosted outside Europe and the United"
                " States. Select Global at https://opencode.ai/console to use it.",
            )
        )
        is None
    ), "the region-block message is already self-actionable"
    assert friendly_go_error(FakeHTTPError(500, "boom")) is None, (
        "unknown failures keep their raw message"
    )
    assert friendly_go_error(RuntimeError("boom")) is None, (
        "plain exceptions are not HTTP errors"
    )

    monkeypatch.setattr(ask_utils_module, "get_env", dict)
    assert friendly_go_error(FakeHTTPError(401, "Invalid credential")) is None, (
        "non-Go endpoints keep their behavior unchanged"
    )


def test_ask_question_translates_go_errors(monkeypatch):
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
                "type": "error",
                "error": {
                    "type": "EntitlementError",
                    "message": "OpenCode Go subscription required.",
                },
            }
        ),
    )
    monkeypatch.setattr(
        ask_utils_module,
        "get_env",
        lambda: {"BASE_URL": GO_URL},
    )
    monkeypatch.setattr(config_module, "load_config", dict)
    monkeypatch.setattr(ask_utils_module, "get_logger", lambda: _QuietLogger())
    try:
        ask_question(
            FailingChat(original),
            "glm-5.3-flash",
            [{"role": "user", "content": "hi"}],
            delay=0,
        )
    except RuntimeError as translated:
        assert "Subscribe" in str(translated)
        assert translated.__cause__ is original, (
            "the raw error stays reachable for the log"
        )
    else:
        raise AssertionError("a Go entitlement error must translate")

    monkeypatch.setattr(ask_utils_module, "get_env", dict)
    try:
        ask_question(
            FailingChat(original),
            "glm-5.3-flash",
            [{"role": "user", "content": "hi"}],
            delay=0,
        )
    except FakeHTTPError as propagated:
        assert propagated is original, (
            "off Go the original exception propagates unchanged"
        )
    else:
        raise AssertionError("the original error must propagate off Go")


class QuietLogger:
    """Absorbs the logger calls the error paths make."""

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


_QuietLogger = QuietLogger


def test_setup_preset_offers_go():
    from syna import setup

    preset = setup.PROVIDERS["opencode-go"]
    assert preset["base_url"] == GO_URL
    assert preset["keys_url"] == "https://opencode.ai/console"
    assert preset["model"] == "glm-5.3-flash"
    assert preset["needs_key"] is True
    assert preset["key_prefix"] == "oc_sk_"
    assert "stt_model" not in preset, "Go has no speech or image-generation endpoints"


def test_create_model_client_names_the_agent(monkeypatch):
    import syna.conversation.session as session_module
    from syna.conversation.session import create_model_client

    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {"OPENROUTER_API_KEY": "oc_sk_test", "BASE_URL": GO_URL},
    )
    monkeypatch.setattr(session_module, "load_config", lambda: FAKE_RETRY_CONFIG)
    client = create_model_client()
    assert client.sdk_configuration.user_agent.startswith("syna/"), (
        "Go refuses generic SDK user agents; Syna names itself everywhere"
    )
    assert "speakeasy" not in client.sdk_configuration.user_agent


GO_MODELS_FIXTURE = {
    "object": "list",
    "data": [
        {
            "id": "glm-5.3-flash",
            "object": "model",
            "type": "chat",
            "modalities": {"input": ["text"], "output": ["text"]},
            "limit": {"context": 1000000, "output": 384000},
        },
        {
            "id": "deepseek-v4.1-flash",
            "object": "model",
            "type": "chat",
            "modalities": {
                "input": ["text", "image/jpeg", "image/png"],
                "output": ["text"],
            },
            "limit": {"context": 1000000, "output": 384000},
        },
        {
            "id": "beam-free",
            "object": "model",
            "type": "chat",
            "limit": {},
        },
    ],
}


class FakeHttpResponse:
    def __init__(self, status_code=200, payload=None, error=None):
        self.status_code = status_code
        self.payload = payload
        self.error = error

    def json(self):
        if self.error is not None:
            raise self.error
        return self.payload


def test_chat_response_tolerates_missing_fingerprint():
    """Go omits system_fingerprint; the session shim makes it optional.

    The response the SDK cannot parse is the one that already succeeded
    on the wire, so a strict field turns every Go request into an
    error. A present value must still parse unchanged.
    """
    from openrouter import components
    from openrouter.utils.unmarshal_json_response import unmarshal_json_response

    import syna.conversation.session  # noqa: F401  (applies the shim)

    body = json.dumps(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": "glm-5.3-flash",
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
            "usage": {"prompt_tokens": 19, "completion_tokens": 3, "total_tokens": 22},
        }
    )

    class FakeWireResponse:
        status_code = 200
        text = ""
        headers: ClassVar[dict] = {}

    result = unmarshal_json_response(components.ChatResult, FakeWireResponse(), body)
    assert result.model == "glm-5.3-flash"
    assert result.choices[0].message.content == "ok"
    assert result.system_fingerprint is None

    body_with_fingerprint = json.dumps(
        {**json.loads(body), "system_fingerprint": "fp_1"}
    )
    full = unmarshal_json_response(
        components.ChatResult, FakeWireResponse(), body_with_fingerprint
    )
    assert full.system_fingerprint == "fp_1"


def test_go_model_facts_parsing(monkeypatch):
    import syna.conversation.session as session_module

    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, headers, timeout))
        return FakeHttpResponse(payload=GO_MODELS_FIXTURE)

    monkeypatch.setattr(session_module.httpx, "get", fake_get)
    monkeypatch.setattr(session_module, "load_base_url", lambda: GO_URL)
    lengths, image_support = session_module._load_go_model_facts("oc_sk_test")
    assert lengths == {
        "glm-5.3-flash": 1000000,
        "deepseek-v4.1-flash": 1000000,
    }, "the context window lives at limit.context; bogus entries drop out"
    assert image_support == {
        "glm-5.3-flash": False,
        "deepseek-v4.1-flash": True,
        "beam-free": False,
    }, "image/* input modalities mark image support"
    url, headers, _timeout = calls[0]
    assert url == "https://opencode.ai/inference/go/v1/models", (
        "the models list hangs off the service root, not the chat path"
    )
    assert headers["Authorization"] == "Bearer oc_sk_test"
    assert headers["User-Agent"].startswith("syna/")

    def failing_get(url, headers=None, timeout=None):
        raise ConnectionError("down")

    monkeypatch.setattr(session_module.httpx, "get", failing_get)
    assert session_module._load_go_model_facts("oc_sk_test") == ({}, {}), (
        "a failing fetch fails open, cached by the caller"
    )

    def unauthorized_get(url, headers=None, timeout=None):
        return FakeHttpResponse(status_code=403)

    monkeypatch.setattr(session_module.httpx, "get", unauthorized_get)
    assert session_module._load_go_model_facts("oc_sk_test") == ({}, {}), (
        "a rejected fetch is logged and fails open, not parsed as data"
    )


def test_context_fetch_covers_go_and_openrouter_only(monkeypatch):
    import syna.conversation.session as session_module

    started = []

    class FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            started.append(target)

        def start(self):
            pass

    monkeypatch.setattr(session_module.threading, "Thread", FakeThread)
    monkeypatch.setattr(session_module, "_context_fetch_started", False)
    monkeypatch.setattr(session_module, "load_base_url", lambda: GO_URL)
    session_module.ensure_context_fetch()
    assert len(started) == 1, "Go endpoints fetch the models list too"

    monkeypatch.setattr(session_module, "_context_fetch_started", False)
    monkeypatch.setattr(
        session_module, "load_base_url", lambda: "http://localhost:11434/v1"
    )
    session_module.ensure_context_fetch()
    assert len(started) == 1, "endpoints without a models list never fetch"


def test_binding_go_meter_selection():
    from syna.conversation.session import _binding_go_meter

    assert _binding_go_meter(
        {
            "rolling": {"status": "ok", "percent": 30, "resetsAt": "t-5h"},
            "weekly": {"status": "ok", "percent": 10, "resetsAt": "t-w"},
            "monthly": {"status": "ok", "percent": 63, "resetsAt": "t-m"},
        }
    ) == {
        "meter": "monthly",
        "percent": 63,
        "resets_at": "t-m",
    }, "the closest-to-limit meter is the binding one"
    assert _binding_go_meter({"monthly": {"percent": "bogus"}}) is None
    assert _binding_go_meter({}) is None
    assert _binding_go_meter({"rolling": "not-a-dict"}) is None


def test_fetch_go_allowance_parses_and_fails_open(monkeypatch):
    import syna.conversation.session as session_module

    payload = {
        "usage": {
            "rolling": {"status": "ok", "percent": 0, "resetsAt": "t-5h"},
            "weekly": {"status": "ok", "percent": 30, "resetsAt": "t-w"},
            "monthly": {"status": "ok", "percent": 63, "resetsAt": "t-m"},
        }
    }
    monkeypatch.setattr(session_module, "load_base_url", lambda: GO_URL)

    def ok_get(url, headers=None, timeout=None):
        return FakeHttpResponse(payload=payload)

    monkeypatch.setattr(session_module.httpx, "get", ok_get)
    binding = session_module._fetch_go_allowance("oc_sk_test")
    assert binding == {"meter": "monthly", "percent": 63, "resets_at": "t-m"}

    def unauthorized_get(url, headers=None, timeout=None):
        return FakeHttpResponse(status_code=401)

    monkeypatch.setattr(session_module.httpx, "get", unauthorized_get)
    assert session_module._fetch_go_allowance("bad") is None

    def malformed_get(url, headers=None, timeout=None):
        return FakeHttpResponse(payload={"error": "nope"})

    monkeypatch.setattr(session_module.httpx, "get", malformed_get)
    assert session_module._fetch_go_allowance("oc_sk_test") is None

    def raising_get(url, headers=None, timeout=None):
        raise ConnectionError("down")

    monkeypatch.setattr(session_module.httpx, "get", raising_get)
    assert session_module._fetch_go_allowance("oc_sk_test") is None


def test_load_go_allowance_skips_off_go_and_caches(monkeypatch):
    import syna.conversation.session as session_module

    monkeypatch.setattr(session_module, "is_opencode_go", lambda: False)

    def exploding_get(url, headers=None, timeout=None):
        raise AssertionError("off Go nothing may be fetched")

    monkeypatch.setattr(session_module.httpx, "get", exploding_get)
    assert session_module.load_go_allowance() is None

    monkeypatch.setattr(session_module, "is_opencode_go", lambda: True)
    fresh = {"meter": "monthly", "percent": 63, "resets_at": "t-m"}
    monkeypatch.setattr(session_module, "_go_allowance_cache", fresh)
    monkeypatch.setattr(session_module, "_go_allowance_fetched_at", time.monotonic())
    monkeypatch.setattr(session_module, "get_env", lambda: {"X": "y"})

    def exploding_fetch(api_key):
        raise AssertionError("a fresh reading must not refetch within the TTL")

    assert session_module.load_go_allowance() is fresh, (
        "within the TTL the cached reading is served"
    )

    monkeypatch.setattr(session_module, "_go_allowance_cache", None)
    monkeypatch.setattr(
        session_module,
        "_go_allowance_fetched_at",
        time.monotonic() - 2 * session_module.GO_ALLOWANCE_TTL_S,
    )
    monkeypatch.setattr(
        session_module,
        "get_env",
        lambda: {"OPENROUTER_API_KEY": "oc_sk_test"},
    )
    monkeypatch.setattr(session_module, "_fetch_go_allowance", lambda api_key: fresh)
    assert session_module.load_go_allowance() == fresh

    monkeypatch.setattr(session_module, "_go_allowance_cache", None)
    monkeypatch.setattr(session_module, "_go_allowance_fetched_at", time.monotonic())

    def exploding_fetch_after_expiry(api_key):
        raise AssertionError(
            "a failed attempt must wait out the TTL, not retry per request"
        )

    monkeypatch.setattr(
        session_module, "_fetch_go_allowance", exploding_fetch_after_expiry
    )
    assert session_module.load_go_allowance() is None, (
        "a struggling endpoint is asked at most once per TTL"
    )


def test_usage_event_carries_allowance_on_go(monkeypatch):
    import syna.conversation.session as session_module
    from syna.conversation.session import AgentSession

    events = []
    session = AgentSession(
        session_id="allowance-event-test",
        on_event=lambda event: events.append(event),
    )
    allowance = {"meter": "monthly", "percent": 63, "resets_at": "t-m"}
    monkeypatch.setattr(session_module, "is_opencode_go", lambda: True)
    monkeypatch.setattr(session_module, "load_go_allowance", lambda: allowance)
    monkeypatch.setattr(
        session_module, "resolved_context_window_for", lambda model: 1000
    )
    session._record_main_usage(500, 0, 0.0)
    usage_events = [event for event in events if event["type"] == "usage"]
    assert usage_events and usage_events[0]["allowance"] == allowance, (
        "on Go the usage event carries the binding allowance meter"
    )
    assert usage_events[0]["context_window"] == 1000

    monkeypatch.setattr(session_module, "is_opencode_go", lambda: False)
    session._record_main_usage(600, 0, 0.01)
    latest = [event for event in events if event["type"] == "usage"][-1]
    assert "allowance" not in latest, "off Go the event keeps the OpenRouter shape"


def test_setup_translates_go_subscription_errors():
    from syna.setup import _friendly_endpoint_error

    entitlement = _friendly_endpoint_error(
        json.dumps(
            {
                "type": "error",
                "error": {
                    "type": "EntitlementError",
                    "message": "OpenCode Go subscription required.",
                },
            }
        )
    )
    assert "OpenCode Go subscription" in entitlement, (
        "the wizard's fragment must name what to verify"
    )
    assert _friendly_endpoint_error("Invalid credential") == (
        "the API key, please review it and try again."
    ), "Go's 401 wording maps to the key guidance too"
    region = _friendly_endpoint_error(
        "This OpenCode Go model is hosted outside Europe and the United"
        " States. Select Global at https://opencode.ai/console to use it."
    )
    assert region.startswith("This OpenCode Go model"), (
        "the self-actionable region message passes through untouched"
    )


def main():
    from _runner import run_suite

    run_suite(
        [
            test_go_endpoint_classification,
            test_session_header_by_endpoint_family,
            test_sticky_routing_fields_stay_absent_on_go,
            test_ask_question_sends_session_header_on_go,
            test_friendly_go_error_classification,
            test_ask_question_translates_go_errors,
            test_setup_preset_offers_go,
            test_setup_translates_go_subscription_errors,
            test_create_model_client_names_the_agent,
            test_chat_response_tolerates_missing_fingerprint,
            test_go_model_facts_parsing,
            test_context_fetch_covers_go_and_openrouter_only,
            test_binding_go_meter_selection,
            test_fetch_go_allowance_parses_and_fails_open,
            test_load_go_allowance_skips_off_go_and_caches,
            test_usage_event_carries_allowance_on_go,
        ]
    )


if __name__ == "__main__":
    main()
