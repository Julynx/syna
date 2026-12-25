"""Runtime configuration and logging setup for Syna."""

import json
import logging
import logging.handlers
import math
import os
import re
import threading
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from .paths import asset_path, get_data_home, read_asset_text

# Log rotation: the file logger captures tool outputs, so it can grow
# without bound; 3 rotating files of 16 MB cap the disk cost.
LOG_MAX_BYTES = 16 * 1024 * 1024
LOG_BACKUP_COUNT = 2

DEFAULT_COMMAND_TIMEOUT_S = 50
DEFAULT_TOOL_CALL_TIMEOUT_S = 60
# The model-request timeout in milliseconds (httpx read timeout). The
# requests are not streamed, so nothing reaches the client until the
# provider has generated the whole response: a long final answer on a
# large prompt can legitimately exceed 120 s, which surfaced as a
# dead-ending ReadTimeout on a real run. 200 s leaves headroom above
# the slowest observed legitimate responses.
DEFAULT_REQUEST_TIMEOUT_MS = 200000
# Per-reply tool-call cap: beyond it nothing in the reply executes.
# Legitimate batches are small; a reply past the cap is almost always a
# degeneration loop, and a full one burns the whole output budget.
DEFAULT_MAX_TOOL_CALLS_PER_REPLY = 20
# Tool-output elision budget. Without an explicit
# `max_command_output_chars`, the budget is a fraction of the model's
# context window, so it scales with the model instead of being one fixed
# size: 30% of a 200K-token window is a different cap than 30% of 1M.
# Characters per token uses the latin ratio; CJK-heavy output simply gets
# a larger effective token budget.
OUTPUT_LIMIT_WINDOW_FRACTION = 0.30
OUTPUT_CHARS_PER_TOKEN = 4
# Fallback for the model's real context window when it cannot be known
# (non-OpenRouter endpoints, models missing from the list, a pending or
# failed lookup): the session's compaction trigger resolves to 75% of
# the real window when known, and to this many tokens otherwise. The
# elision budget uses the same stand-in, so no cap floats free of the
# configuration.
DEFAULT_CONTEXT_BUDGET_TOKENS = 250_000

# Timeout budgets for the browser-backed capabilities (web search and
# the browser tool). Deliberately not subject to the Allegro
# scale: starting a stealth browser from cold (process spawn,
# fingerprint setup, cold OS file caches) and a slow search engine do
# not get faster because the user asked the agent to move quickly, and
# a budget that halves with the mode reintroduces the cold-start race
# these budgets exist to prevent. The command budget bounds one browser
# tool command in aggregate (a visit's worst legitimate path is a 30 s
# navigation plus challenge waiting, so 90 s keeps late successes).
DEFAULT_WEB_SEARCH_TIMEOUT_S = 60
DEFAULT_BROWSER_LAUNCH_TIMEOUT_S = 120
DEFAULT_BROWSER_COMMAND_TIMEOUT_S = 90
# How long the harness waits after asking a call to stop before
# detaching from it: the SIGTERM-to-SIGKILL grace.
DEFAULT_MAX_CANCEL_WAIT_S = 10

# The stealth browser's DNS-over-HTTPS resolver. Quad9's unfiltered
# endpoint by default: it bypasses DNS poisoning used by national
# content filters, and Firefox reads HTTPS DNS records through it,
# which upgrades navigation to HTTP/3 where the site offers it
# (bypassing TCP SNI filtering) and applies ECH configs where
# published. TRR mode 2 keeps native DNS as a fallback when the
# resolver is unreachable. Empty disables DoH. The bootstrap IP
# resolves the resolver's own hostname so a poisoning middlebox
# cannot redirect the DoH connection itself. The filtered 9.9.9.9
# endpoint is deliberately avoided: its threat lists block domains
# (Anna's Archive and others) that filtering opponents need.
DEFAULT_BROWSER_DOH_URI = "https://dns10.quad9.net/dns-query"
DEFAULT_BROWSER_DOH_BOOTSTRAP = "9.9.9.10"

# The pod resolves DNS over HTTPS through the same unfiltered resolver,
# so shell tools (curl, pip, apt, git) are immune to resolver poisoning
# too; the bootstrap runs once on container creation and fails open.
DEFAULT_POD_DOH_URI = DEFAULT_BROWSER_DOH_URI
DEFAULT_POD_DOH_BOOTSTRAP = DEFAULT_BROWSER_DOH_BOOTSTRAP
# Secondary bootstrap IP on the same provider, registered as a second
# resolver entry so dnscrypt-proxy fails over when the primary anycast
# address is unreachable. Must belong to the provider in pod_doh_uri.
DEFAULT_POD_DOH_BOOTSTRAP_ALT = "149.112.112.10"

# Canonical provider model defaults. The first-run wizard, the settings
# modal, and the runtime all read these; an unset .env value means the
# default applies.
DEFAULT_MODEL = "~z-ai/glm-flash-latest"
DEFAULT_VERCEL_MODEL = "zai/glm-5.3-flash"
DEFAULT_STT_MODEL = "google/chirp-3"
DEFAULT_TTS_MODEL = "google/gemini-3.8-flash-lite-tts"
DEFAULT_TTS_VOICE = "Kore"
DEFAULT_IMAGE_MODEL = "google/gemini-3.1-flash-image"

DEFAULT_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENCODE_GO_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
DEFAULT_VERCEL_AI_GATEWAY_BASE_URL = "https://ai-gateway.vercel.sh/v1"


def normalize_base_url(base_url: str | None) -> str:
    """Return a BASE_URL value stripped, defaulted, and slash-trimmed.

    Unset or empty falls back to OpenRouter; the trailing slash is
    stripped so URL joins never produce double slashes.
    """
    return ((base_url or "").strip() or DEFAULT_OPENROUTER_BASE_URL).rstrip("/")


def is_openrouter_base_url(base_url: str | None) -> bool:
    """Whether a BASE_URL value points at OpenRouter itself.

    OpenRouter-only request fields such as the top-level `cache_control`
    opt-in are gated on this check. The shared `reasoning` object and
    `session_id` routing field are also accepted by Vercel AI Gateway,
    so those checks cover both endpoint families.
    """
    return normalize_base_url(base_url) == DEFAULT_OPENROUTER_BASE_URL


def is_opencode_go_base_url(base_url: str | None) -> bool:
    """Whether a BASE_URL value points at OpenCode Go itself.

    Go (the OpenCode Console's model subscription) speaks the OpenAI
    wire format but asks its clients for two things no other endpoint
    family needs: a stable `x-opencode-session` header on every chat
    request (its routing and abuse-monitoring key) and a user agent
    that names the client instead of the HTTP library. Body-level
    routing fields (`session_id`, `prompt_cache_key`) are deliberately
    not sent: an unknown top-level field risks the same 400 strict
    endpoints produce. See `opencode_session_headers` and
    `sticky_routing_fields`.
    """
    return normalize_base_url(base_url) == DEFAULT_OPENCODE_GO_BASE_URL


def is_vercel_ai_gateway_base_url(base_url: str | None) -> bool:
    """Whether a BASE_URL value points at Vercel AI Gateway itself.

    AI Gateway speaks the OpenAI Chat Completions format and accepts
    two request fields that strict endpoints reject: the shared
    top-level `reasoning` object and the top-level `session_id` field,
    which pins each conversation to the provider holding its warm
    prompt cache. Token Pass requests use the same endpoint and key,
    selected by a featured model id, so nothing beyond those fields is
    needed to route through it.
    """
    return normalize_base_url(base_url) == DEFAULT_VERCEL_AI_GATEWAY_BASE_URL


def default_model_for_base_url(base_url: str | None) -> str:
    """Return the default model for the configured endpoint family.

    Vercel AI Gateway model ids differ from OpenRouter's alias
    namespace, so an unset MODEL must resolve to a featured Token Pass
    id there instead of the OpenRouter default. Everything else keeps
    the historical OpenRouter default.
    """
    if is_vercel_ai_gateway_base_url(base_url):
        return DEFAULT_VERCEL_MODEL
    return DEFAULT_MODEL


def opencode_session_headers(session_id: str | None) -> dict:
    """Return the HTTP header OpenCode Go requires on chat requests.

    Go asks every client to send a stable session id in
    `x-opencode-session` for each conversation, so it can route the
    conversation's requests consistently and keep its prompt cache
    warm. Syna's own conversation session id rides unchanged. Every
    other endpoint family gets no header: their routing keys are
    body-level fields chosen by `sticky_routing_fields`.
    """
    if not session_id:
        return {}
    if not is_opencode_go_base_url(get_env().get("BASE_URL")):
        return {}
    return {"x-opencode-session": session_id}


def sticky_routing_fields(session_id: str | None) -> dict:
    """Return the request-body fields that pin provider cache routing.

    OpenRouter and Vercel AI Gateway accept a top-level `session_id`
    as their sticky-routing key, keeping every request of a
    conversation on the provider that holds the warm prompt cache.
    OpenAI's documented equivalent is `prompt_cache_key`. Strict
    OpenAI-compatible endpoints may reject unknown top-level fields
    with a 400 (the same failure mode the ungated `reasoning` object
    had), so other custom BASE_URLs get neither field and rely on the
    providers' automatic prefix caching.
    """
    if not session_id:
        return {}
    base_url = normalize_base_url(get_env().get("BASE_URL"))
    if base_url in (
        DEFAULT_OPENROUTER_BASE_URL,
        DEFAULT_VERCEL_AI_GATEWAY_BASE_URL,
    ):
        return {"session_id": session_id}
    if base_url == DEFAULT_OPENAI_BASE_URL:
        return {"prompt_cache_key": session_id}
    return {}


DEFAULT_ANTHROPIC_CACHE_TTL = "1h"


def cache_control_fields(model: str | None) -> dict:
    """Return the request-body field that opts a model into prompt caching.

    Most providers cache automatically, but Anthropic does not: without
    an explicit opt-in a Claude conversation gets zero prompt caching.
    On OpenRouter, a top-level `cache_control` enables Anthropic's
    automatic mode - the breakpoint sits on the last cacheable block and
    advances as the conversation grows, which matches an append-only
    agent history. Cache reads run at 0.1x input price; writes at 1.25x
    (5-minute TTL) or 2x (1-hour TTL), so the default of one hour suits
    this workload: agent turns routinely pause longer than five minutes
    between requests (pod commands run up to twenty, browser sessions
    and subagents longer still), and after a 5-minute expiry the whole
    conversation prefix re-bills at 1x - one avoided re-bill pays the
    write premium many times over. Sessions that stay under five-minute
    gaps pay at most the write premium on prefixes they would have
    re-written anyway. Every other model and endpoint gets no field:
    providers that cache automatically need no opt-in, and strict custom
    endpoints reject unknown fields.
    """
    if not model or not model.lstrip("~").startswith("anthropic/"):
        return {}
    if normalize_base_url(get_env().get("BASE_URL")) != DEFAULT_OPENROUTER_BASE_URL:
        return {}
    directive: dict = {"type": "ephemeral"}
    if load_config().get("anthropic_cache_ttl", DEFAULT_ANTHROPIC_CACHE_TTL) == "1h":
        directive["ttl"] = "1h"
    return {"cache_control": directive}


# Feature toggles edited in the settings modal. Voice stays available with
# default models but voice mode itself starts off; image generation is
# opt-in because it is expensive and model-initiated.
DEFAULT_VOICE_ENABLED = True
DEFAULT_IMAGE_GENERATION_ENABLED = False
# Hands-free voice mode: the client reopens the microphone after each
# reply. Opt-in like voice mode itself.
DEFAULT_CONTINUOUS_CONVERSATION = False
# Launch-time self-update against PyPI for globally installed copies,
# delegated to the auto-self-update package; AUTO_UPDATE_ENV overrides
# the config key and doubles as the settings-restart exemption.
DEFAULT_AUTO_UPDATE = True
AUTO_UPDATE_ENV = "SYNA_NO_AUTO_UPDATE"


def load_auto_update_enabled() -> bool:
    """Whether the launch-time PyPI self-update check runs.

    Fails closed on an unreadable config: skipping one update check is
    cheaper than crashing an entry point on a broken config.json.
    """
    if os.environ.get(AUTO_UPDATE_ENV):
        return False
    try:
        return bool(load_config().get("auto_update", DEFAULT_AUTO_UPDATE))
    except Exception:
        logging.getLogger("syna").exception(
            "Could not read the auto-update setting; skipping the check"
        )
        return False


# The recorded window is thread-local by design: concurrent sessions on
# different threads (web sessions, subagents) may run different models,
# and one turn's lookup must not define another turn's output budget.
_context_window_state = threading.local()


def set_context_window_tokens(tokens: int | None) -> None:
    """Set the calling thread's model context window, in tokens.

    Called by the session once per turn on the turn thread from the
    model-facts lookup, and re-registered onto each tool-call worker
    thread so the reader scripts and parsers see the same window. None
    clears the override; the output-limit budget then assumes the largest
    context in common use instead of the real window.
    """
    _context_window_state.tokens = tokens


def get_context_window_tokens() -> int | None:
    """Return the calling thread's recorded context window, or None."""
    return getattr(_context_window_state, "tokens", None)


def _valid_positive_int(value: Any) -> int | None:
    """The configured numeric value as a positive int, or None when unusable.

    Anything a hand edit or a rogue API client can put in a numeric
    config key — a string, a boolean, NaN, Infinity, zero, a negative —
    must not crash callers or silently mean something else: an unusable
    value falls back to the caller's default.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    number = int(value)
    return number if number > 0 else None


def _valid_output_limit(value: Any) -> int | None:
    """The configured output limit as a positive int, or None when unusable.

    An unusable value falls back to the dynamic budget the same way a
    bogus `context_budget_tokens` falls back to the default.
    """
    return _valid_positive_int(value)


def _fallback_window_tokens() -> int:
    """The context tokens assumed when the model's real window is unknown.

    The configured `context_budget_tokens` plays the context's role —
    the same fallback the session budget uses — so the elision cap stays
    tied to the configuration instead of assuming some large window.
    """
    configured = load_config().get("context_budget_tokens")
    if (
        isinstance(configured, int)
        and not isinstance(configured, bool)
        and configured > 0
    ):
        return configured
    return DEFAULT_CONTEXT_BUDGET_TOKENS


def load_output_limit_chars() -> int:
    """Return the character limit at which tool output is elided.

    A single tool message may occupy at most 30% of the model's context:
    an explicit `max_command_output_chars` wins, otherwise the limit is
    30% of the context window expressed in characters (4 per token, the
    latin estimate the estimator standardizes on), and when the window
    is unknown the configured `context_budget_tokens` stands in for it.
    """
    configured = _valid_output_limit(load_config().get("max_command_output_chars"))
    if configured is not None:
        return configured
    window = get_context_window_tokens() or _fallback_window_tokens()
    return int(window * OUTPUT_LIMIT_WINDOW_FRACTION * OUTPUT_CHARS_PER_TOKEN)


@lru_cache(maxsize=1)
def get_env() -> dict[str, str]:
    """Read the .env file in the Syna data home and return its values."""
    return dotenv_values(get_data_home() / ".env")


@lru_cache(maxsize=1)
def load_config() -> dict[str, Any]:
    """Load configuration values from config.json in the Syna data home.

    The data home is seeded with the bundled defaults on first run. To
    keep existing installs working across upgrades, the bundled defaults
    are merged under the user's file: keys the user's file lacks appear
    with their default values (an old config.json predating a new
    required key no longer crashes callers that index directly), and
    every user-set value wins. Files written by older versions are
    migrated once (see `_migrate_config`). The configuration is cached
    after the first read; treat the returned dict as read-only and
    expect a restart to pick up edits.
    """
    config_path = get_data_home() / "config.json"
    with open(config_path, encoding="utf-8") as config_file:
        user_config = json.load(config_file)
    merged = _merge_values(_bundled_defaults(), user_config)
    return _migrate_config(config_path, user_config, merged)


# Bump when a release needs to transform config files written by older
# versions. The bundled config.json ships the current value, so fresh
# seeds never migrate; existing files get the stamp the first time the
# migration runs.
CONFIG_VERSION = 6


def _matches_seed(value: Any, seed: int) -> bool:
    """Whether a value is the given old seeded default in any numeric shape.

    Seeds ship as numbers, but a hand edit can carry the same value as a
    string or a float; all of them are the stale seed, not a deliberate
    choice, and must not pin the old default forever.
    """
    if isinstance(value, bool):
        return False
    try:
        return int(value) == seed
    except (TypeError, ValueError):
        return False


def _migrate_config(
    config_path: Path, user_config: dict[str, Any], merged: dict[str, Any]
) -> dict[str, Any]:
    """Apply one-time upgrades to a config file written by older versions.

    Version 2 exists because a default flip cannot reach existing
    installs through the merge alone: a seeded `"anthropic_cache_ttl":
    "5m"` wins over the bundled `"1h"` forever, and nothing distinguishes
    a deliberate user choice from the stale seeded default. The
    migration therefore treats the exact old default as stale and drops
    the retired `elide_min_chars` key.

    Version 3 raises the model-request timeout from the old 120 s default
    to 200 s: a non-streaming response on a large prompt can legitimately
    take longer than 120 s to arrive, so a seeded 120000 wins over the
    bundled 200000 the same way the stale TTL did.

    Version 4 replaces the fixed `max_command_output_chars` seed (40000)
    with a dynamic budget: 30% of the model's context window. The old
    seed wins over the dynamic default the same way the stale timeout
    did, so it is dropped and the bundled null (auto) applies.

    Version 5 raises `elide_keep_chars` from the seeded 200 to 400: at
    an 800-character excerpt the line-aware elision preserves the line
    count and numbering of a typical numbered read, which a 400-character
    excerpt structurally cannot. The seeded 200 is dropped the same way.

    Version 6 makes the recent-window token cap scale with the model:
    the seeded fixed 40000 tokens is 20% of a 200K window but only 4% of
    a 1M one, so big-context models lost sight of their recent work far
    too soon. The seed is dropped; the session derives the cap from the
    resolved budget (10% of it, floored at the 40000 default) unless the
    user sets an explicit value.

    Each version's work runs only for files stamped below it, so an
    explicit value written alongside a current stamp is a user choice,
    not a stale seed. The corrected file is persisted when possible; a
    read-only data home still gets the corrected values for this
    process, and the migration retries next launch. Users who
    deliberately want the old behavior re-set it in config.json after
    upgrading.
    """
    try:
        version = int(user_config.get("config_version", 0))
    except (TypeError, ValueError):
        version = 0
    if version >= CONFIG_VERSION:
        return merged
    stale_ttl = version < 2 and user_config.get("anthropic_cache_ttl") == "5m"
    retired_min_chars = version < 2 and "elide_min_chars" in user_config
    stale_timeout = version < 3 and user_config.get("timeout_ms") == 120000
    stale_output_limit = version < 4 and _matches_seed(
        user_config.get("max_command_output_chars"), 40000
    )
    stale_keep_chars = version < 5 and _matches_seed(
        user_config.get("elide_keep_chars"), 200
    )
    stale_keep_recent = version < 6 and _matches_seed(
        user_config.get("elide_keep_recent_tokens"), 40000
    )
    updated = dict(user_config)
    updated["config_version"] = CONFIG_VERSION
    if stale_ttl:
        updated["anthropic_cache_ttl"] = DEFAULT_ANTHROPIC_CACHE_TTL
        merged["anthropic_cache_ttl"] = DEFAULT_ANTHROPIC_CACHE_TTL
    if stale_timeout:
        updated["timeout_ms"] = DEFAULT_REQUEST_TIMEOUT_MS
        merged["timeout_ms"] = DEFAULT_REQUEST_TIMEOUT_MS
    if retired_min_chars:
        del updated["elide_min_chars"]
    if stale_output_limit:
        del updated["max_command_output_chars"]
        merged["max_command_output_chars"] = None
    if stale_keep_chars:
        del updated["elide_keep_chars"]
        merged["elide_keep_chars"] = DEFAULT_ELIDE_KEEP_CHARS
    if stale_keep_recent:
        del updated["elide_keep_recent_tokens"]
        merged["elide_keep_recent_tokens"] = None
    try:
        temp_path = config_path.with_name(config_path.name + ".tmp")
        with open(temp_path, "w", encoding="utf-8") as config_file:
            json.dump(updated, config_file, indent=2)
        os.replace(temp_path, config_path)
        global _pending_migration_notice
        _pending_migration_notice = (
            f"Migrated config.json to version {CONFIG_VERSION}"
            + _migration_change_summary(
                stale_ttl,
                retired_min_chars,
                stale_timeout,
                stale_output_limit,
                stale_keep_chars,
                stale_keep_recent,
            )
        )
    except OSError:
        global _migration_persist_failed
        _migration_persist_failed = True
        _pending_migration_notice = (
            f"Migrated config.json to version {CONFIG_VERSION}"
            + _migration_change_summary(
                stale_ttl,
                retired_min_chars,
                stale_timeout,
                stale_output_limit,
                stale_keep_chars,
                stale_keep_recent,
            )
            + " (in memory only; the file could not be updated)"
        )
        logging.getLogger(__name__).warning(
            "Could not persist the config.json migration;"
            " the corrected values apply to this run only",
            exc_info=True,
        )
        temp_path = config_path.with_name(config_path.name + ".tmp")
        try:
            temp_path.unlink()
        except OSError:
            pass
    return merged


# One-time migration notices cannot go through get_logger(): it reads
# this very config, and inside the not-yet-cached first load_config call
# that would recurse. get_logger emits the held notice once the file
# handler exists, so the migration is visible in syna.log like any other
# event.
_pending_migration_notice: str | None = None
_migration_persist_failed = False


def _migration_change_summary(
    stale_ttl: bool,
    retired_min_chars: bool,
    stale_timeout: bool,
    stale_output_limit: bool,
    stale_keep_chars: bool,
    stale_keep_recent: bool,
) -> str:
    """The parenthesized description of what a config migration changed."""
    changes = []
    if stale_ttl:
        changes.append("anthropic_cache_ttl 5m -> 1h")
    if retired_min_chars:
        changes.append("dropped elide_min_chars")
    if stale_timeout:
        changes.append(f"timeout_ms 120000 -> {DEFAULT_REQUEST_TIMEOUT_MS}")
    if stale_output_limit:
        changes.append("max_command_output_chars 40000 -> auto")
    if stale_keep_chars:
        changes.append(f"elide_keep_chars 200 -> {DEFAULT_ELIDE_KEEP_CHARS}")
    if stale_keep_recent:
        changes.append("elide_keep_recent_tokens 40000 -> auto")
    return f" ({'; '.join(changes)})" if changes else ""


def _bundled_defaults() -> dict[str, Any]:
    """The shipped config.json defaults; empty when they cannot be read."""
    try:
        with open(asset_path("config.json"), encoding="utf-8") as defaults_file:
            return json.load(defaults_file)
    except (OSError, ValueError):
        return {}


def _merge_values(defaults: Any, override: Any) -> Any:
    """Merge two config values recursively; the override wins."""
    if isinstance(defaults, dict) and isinstance(override, dict):
        merged = dict(defaults)
        for key, value in override.items():
            merged[key] = _merge_values(merged.get(key), value)
        return merged
    return override


def save_config(updates: dict[str, Any]) -> Path:
    """Merge updates into config.json in the Syna data home and clear cache.

    The write is atomic (temp file plus rename): a crash or full disk
    mid-write must not leave a truncated config behind.
    """
    config_path = get_data_home() / "config.json"
    current = {}
    if config_path.is_file():
        try:
            with open(config_path, "r", encoding="utf-8") as config_file:
                current = json.load(config_file)
        except Exception:
            # The existing file is unreadable (hand-edited or crash-
            # truncated); say so instead of silently discarding the
            # user's whole configuration.
            logger = logging.getLogger("syna")
            if not logger.handlers:
                logging.basicConfig()
            logger.warning(
                "config.json could not be parsed; the file is replaced"
                " by the new settings only. A copy of the unreadable"
                " file is kept at %s.bad.",
                config_path,
            )
            try:
                config_path.replace(config_path.with_name(config_path.name + ".bad"))
            except OSError:
                pass
            current = {}
    current.update(updates)
    temp_path = config_path.with_name(config_path.name + ".tmp")
    with open(temp_path, "w", encoding="utf-8") as config_file:
        json.dump(current, config_file, indent=2)
    os.replace(temp_path, config_path)
    load_config.cache_clear()
    return config_path


def get_logger() -> logging.Logger:
    """Configure file-based logging for the application and return the logger."""
    config = load_config()
    log_file_name = config.get("log_file", "syna.log")
    log_file_path = _contained_data_home_path(log_file_name, "syna.log")

    logger = logging.getLogger("syna")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        file_handler = logging.handlers.RotatingFileHandler(
            log_file_path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        formatter = logging.Formatter(
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
        # Bollard logs its operational messages (machine bring-up, the
        # engine self-heal) through its own logger tree; sharing the
        # file handler keeps them in the syna log instead of leaving
        # them console-only.
        bollard_logger = logging.getLogger("bollard")
        bollard_logger.addHandler(file_handler)
        bollard_logger.setLevel(logging.INFO)

    global _pending_migration_notice
    if _pending_migration_notice:
        logger.info(_pending_migration_notice)
        if _migration_persist_failed:
            logger.warning(
                "The migration could not be persisted; it will run again"
                " on the next launch."
            )
        _pending_migration_notice = None
    return logger


def _contained_data_home_path(name: str, default: str) -> Path:
    """Join a config-controlled file name to the data home, contained.

    A `..`-prefix or absolute path in a setting like `log_file` would
    otherwise point the log or the session dumps anywhere the process
    can write; such values fall back to the default with a warning.
    """
    candidate = (get_data_home() / name).resolve()
    data_home = get_data_home().resolve()
    try:
        candidate.relative_to(data_home)
    except ValueError:
        logging.getLogger("syna").warning(
            "Configured file name %r escapes the data home; using %r instead.",
            name,
            default,
        )
        return data_home / default
    return candidate


def get_session_dump_path(session_id: str | None = None) -> Path:
    """Get the path to the session dump file, where the messages array will be saved.

    When 'session_id' is given, it is woven into the file name (e.g.
    'message-session-log-<id>.json') so that concurrent sessions in server
    mode never overwrite each other's dumps. The id is sanitized to safe
    file-name characters and capped in length first.
    """
    config = load_config()
    dump_file_name = config.get("session_dump_file", "message-session-log.json")
    if session_id:
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "-", str(session_id))[:64]
        configured_path = Path(dump_file_name)
        suffix = configured_path.suffix or ".json"
        dump_file_name = f"{configured_path.stem}-{safe_id}{suffix}"
    return _contained_data_home_path(dump_file_name, "message-session-log.json")


def load_request_timeout_ms() -> int:
    """Return the model-request timeout in milliseconds from the configuration."""
    return int(load_config().get("timeout_ms", DEFAULT_REQUEST_TIMEOUT_MS))


def load_command_timeout_s() -> int:
    """Return the per-command timeout in seconds from the configuration.

    The active thread's Allegro scale (set_timeout_scale) applies: the
    session worker runs a whole turn on one thread, so the halved value
    is enforced exactly for the duration of an Allegro turn and never
    leaks into concurrent sessions on other threads.
    """
    return _apply_timeout_scale(
        load_config().get("command_timeout_s", DEFAULT_COMMAND_TIMEOUT_S)
    )


def load_tool_call_timeout_s() -> float:
    """Return the per-tool-call timeout in seconds from the configuration.

    Subject to the calling thread's Allegro scale, like
    load_command_timeout_s.
    """
    return _apply_timeout_scale(
        load_config().get("tool_call_timeout_s", DEFAULT_TOOL_CALL_TIMEOUT_S)
    )


def load_max_tool_calls_per_reply() -> int:
    """Return the per-reply tool-call cap from the configuration.

    Replies beyond the cap execute nothing: legitimate batches are
    small, so an oversized reply is almost always a degeneration loop,
    and skipping it whole keeps one bad reply from flooding the history.
    """
    return int(
        load_config().get("max_tool_calls_per_reply", DEFAULT_MAX_TOOL_CALLS_PER_REPLY)
    )


_timeout_scale = threading.local()

ALLEGRO_TIMEOUT_SCALE = 0.5
MIN_SCALED_TIMEOUT_S = 1


def set_timeout_scale(scale: float | None) -> None:
    """Set the calling thread's multiplicative timeout scale.

    Called by the session around a turn: 0.5 halves the command and
    tool-call timeouts for Allegro mode. None clears the override. The
    scale is thread-local by design; other sessions on other threads
    keep their configured timeouts.
    """
    _timeout_scale.scale = scale


def scale_seconds(seconds: float, scale: float) -> float:
    """Scale a timeout, floored at one second.

    Half-up rounding for whole-second timeouts, matching the web UI's
    Math.round so the settings note and the enforcement layer agree on
    odd configured values. Integer inputs return integers.
    """
    scaled = max(MIN_SCALED_TIMEOUT_S, seconds * scale)
    return math.floor(scaled + 0.5) if isinstance(seconds, int) else scaled


def _apply_timeout_scale(seconds):
    """Apply the calling thread's timeout scale, floored at one second."""
    scale = getattr(_timeout_scale, "scale", None)
    if not scale or scale == 1:
        return seconds
    return scale_seconds(seconds, scale)


def load_web_search_timeout_s() -> float:
    """Return the budget for one web search's engine chain in seconds.

    Not subject to the Allegro scale (see the module defaults).
    """
    return load_config().get("web_search_timeout_s", DEFAULT_WEB_SEARCH_TIMEOUT_S)


def load_browser_launch_timeout_s() -> float:
    """Return the budget for starting a shared stealth browser.

    Applies to the search browser and the tool browser alike. Not
    subject to the Allegro scale (see the module defaults).
    """
    return load_config().get(
        "browser_launch_timeout_s", DEFAULT_BROWSER_LAUNCH_TIMEOUT_S
    )


def load_browser_command_timeout_s() -> float:
    """Return the aggregate budget for one browser tool command.

    Not subject to the Allegro scale (see the module defaults).
    """
    return load_config().get(
        "browser_command_timeout_s", DEFAULT_BROWSER_COMMAND_TIMEOUT_S
    )


def load_max_cancel_wait_s() -> float:
    """Return how long the harness waits for a stopped call to exit."""
    return load_config().get("max_cancel_wait_s", DEFAULT_MAX_CANCEL_WAIT_S)


def load_browser_doh_uri() -> str:
    """Return the browser's DoH resolver URI; empty disables DoH."""
    return load_config().get("browser_doh_uri", DEFAULT_BROWSER_DOH_URI)


def load_browser_doh_bootstrap() -> str:
    """Return the IP that bootstraps resolution of the DoH resolver name."""
    return load_config().get("browser_doh_bootstrap", DEFAULT_BROWSER_DOH_BOOTSTRAP)


def load_pod_doh_uri() -> str:
    """Return the pod's DoH resolver URI; empty leaves the pod on native DNS."""
    return load_config().get("pod_doh_uri", DEFAULT_POD_DOH_URI)


def load_pod_doh_bootstrap() -> str:
    """Return the IP pinning the pod's DoH connection away from poisoned DNS."""
    return load_config().get("pod_doh_bootstrap", DEFAULT_POD_DOH_BOOTSTRAP)


def load_pod_doh_bootstrap_alt() -> str:
    """Return the secondary bootstrap IP for the pod's resolver failover."""
    return load_config().get("pod_doh_bootstrap_alt", DEFAULT_POD_DOH_BOOTSTRAP_ALT)


DEFAULT_USER_MESSAGE_ARCHIVE_MIN_CHARS = 2000
DEFAULT_USER_MESSAGES_DEST = "/user_messages"
DEFAULT_ELIDE_USER_MESSAGE_HEAD_CHARS = 300
DEFAULT_ELIDE_KEEP_CHARS = 400
DEFAULT_ELIDE_MIN_SAVINGS_TOKENS = 250
DEFAULT_ELIDE_KEEP_RECENT_TOKENS = 40000
DEFAULT_VERIFY_LOG_TAIL_CHARS = 128000

# Background work. Processes and subagents get their own runtime caps,
# independent of the per-call tool timeout: a detached process or
# subagent outlives the tool call that spawned it. Subagent depth counts
# nesting levels including main, so 3 = main -> subagent ->
# sub-subagent, and a sub-subagent cannot spawn further. The concurrent
# cap bounds API spend; wait_for follows its own deadline, not
# tool_call_timeout_s. Tail sizes are measured in characters.
DEFAULT_PROCESS_MAX_RUNTIME_S = 1200
DEFAULT_SUBAGENT_MAX_RUNTIME_S = 1800
DEFAULT_MAX_SUBAGENT_DEPTH = 3
DEFAULT_MAX_CONCURRENT_SUBAGENTS = 4
DEFAULT_WAIT_FOR_TIMEOUT = 120
DEFAULT_CHECK_TAIL_CHARS = 4000
DEFAULT_SUBAGENT_TAIL_CHARS = 1200
DEFAULT_CHECKPOINTS_ENABLED = False


def load_checkpoints_enabled() -> bool:
    """Whether the web UI's rewind checkpoints snapshot the workspace."""
    return bool(load_config().get("checkpoints_enabled", DEFAULT_CHECKPOINTS_ENABLED))


def load_user_message_archive_min_chars() -> int:
    """Return the message length at which user messages are archived verbatim."""
    return load_config().get(
        "user_message_archive_min_chars", DEFAULT_USER_MESSAGE_ARCHIVE_MIN_CHARS
    )


def load_user_messages_dest() -> str:
    """Return the pod directory holding the archived user messages."""
    return load_config().get("user_messages_dest", DEFAULT_USER_MESSAGES_DEST)


def load_elide_user_message_head_chars() -> int:
    """Return how much of an archived user message stays in history."""
    return load_config().get(
        "elide_user_message_head_chars", DEFAULT_ELIDE_USER_MESSAGE_HEAD_CHARS
    )


def load_elide_images() -> bool:
    """Whether old image attachments are elided like old tool outputs."""
    return bool(load_config().get("elide_images", True))


def load_elide_min_savings_tokens() -> int:
    """Return the token saving a rewrite must reach before history is touched.

    Rewriting one history message re-bills the whole prompt-cache suffix
    after it at the uncached rate, so a rewrite that saves a few dozen
    tokens is a net loss: the excerpt is nearly as long as the text, and
    the cache damage dwarfs the gain. Elision therefore only rewrites a
    message when the excerpt removes at least this many tokens, and
    additionally when the tokens after the message are large the
    required saving grows with them (see `context._rewrite_threshold`):
    the re-bill must be repaid within one elision cadence window. The
    budget-exceeded elision path ignores the threshold entirely.
    """
    return load_config().get(
        "elide_min_savings_tokens", DEFAULT_ELIDE_MIN_SAVINGS_TOKENS
    )


def load_elide_keep_recent_tokens() -> int | None:
    """Return the token cap on the recent elision window, or None for auto.

    The recent window is `elide_keep_recent_messages` messages, but
    twelve messages can still hold a fresh ten-thousand-token output, so
    the window is additionally capped at this many tokens: the window
    shrinks until its contents fit. Zero disables the cap.

    None (the seeded value removed by the version 6 migration) means the
    session derives the cap from the resolved budget: 10% of it with the
    default floor, so big-window models keep proportionally more recent
    context instead of a fixed 40000-token slice.
    """
    return _valid_positive_int(load_config().get("elide_keep_recent_tokens"))


def load_elide_keep_chars() -> int:
    """Return how much head and tail of an elided output stays in history.

    The excerpt lets the model recall the shape of an old result (command
    conclusions usually sit in the last lines, listings in the first)
    without re-reading the file; the pointer covers the exact middle.
    """
    return load_config().get("elide_keep_chars", DEFAULT_ELIDE_KEEP_CHARS)


def load_verify_log_tail_chars() -> int:
    """Return how much of the conversation log the work reviewer receives."""
    return load_config().get("verify_log_tail_chars", DEFAULT_VERIFY_LOG_TAIL_CHARS)


def load_process_max_runtime_s() -> int:
    """Return the runtime cap of one detached pod process."""
    return int(
        load_config().get("process_max_runtime_s", DEFAULT_PROCESS_MAX_RUNTIME_S)
    )


def load_subagent_max_runtime_s() -> int:
    """Return the runtime cap of one subagent turn."""
    return int(
        load_config().get("subagent_max_runtime_s", DEFAULT_SUBAGENT_MAX_RUNTIME_S)
    )


def load_max_subagent_depth() -> int:
    """Return the subagent nesting depth cap, counting main."""
    return int(load_config().get("max_subagent_depth", DEFAULT_MAX_SUBAGENT_DEPTH))


def load_max_concurrent_subagents() -> int:
    """Return how many subagents may run at once."""
    return int(
        load_config().get("max_concurrent_subagents", DEFAULT_MAX_CONCURRENT_SUBAGENTS)
    )


def load_wait_for_timeout() -> int:
    """Return the default deadline of one wait_for call."""
    return int(load_config().get("wait_for_timeout", DEFAULT_WAIT_FOR_TIMEOUT))


def load_check_tail_chars() -> int:
    """Return how many characters of output the check tools tail."""
    return int(load_config().get("check_tail_chars", DEFAULT_CHECK_TAIL_CHARS))


def load_subagent_tail_chars() -> int:
    """Return how many transcript characters a subagent check previews.

    A transcript tail is whole JSON-escaped messages, far denser than a
    process's plain output tail, so it gets its own smaller budget; the
    check text always points at the full transcript path regardless.
    """
    return int(
        load_config().get("subagent_check_tail_chars", DEFAULT_SUBAGENT_TAIL_CHARS)
    )


__all__ = [
    "asset_path",
    "default_model_for_base_url",
    "get_data_home",
    "is_opencode_go_base_url",
    "is_vercel_ai_gateway_base_url",
    "load_browser_launch_timeout_s",
    "load_check_tail_chars",
    "load_checkpoints_enabled",
    "load_command_timeout_s",
    "load_config",
    "load_max_cancel_wait_s",
    "load_max_concurrent_subagents",
    "load_max_subagent_depth",
    "load_output_limit_chars",
    "load_process_max_runtime_s",
    "load_subagent_max_runtime_s",
    "load_subagent_tail_chars",
    "load_tool_call_timeout_s",
    "load_wait_for_timeout",
    "load_web_search_timeout_s",
    "opencode_session_headers",
    "read_asset_text",
    "scale_seconds",
    "set_timeout_scale",
]
