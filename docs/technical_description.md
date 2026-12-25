# Syna: Technical Description

This document is the complete map of how Syna works, organized by topic
rather than by source file. Chapters 1–4 cover operations, configuration,
and the runtime architecture; chapters 5–9 walk the stack from the wire
protocol to the web server; chapters 10–13 cover the client surfaces,
voice, and testing. The module map in [Architecture](#4-architecture)
locates any source file in one hop.

- [1. Overview](#1-overview)
- [2. Running and operations](#2-running-and-operations)
- [3. Configuration](#3-configuration)
- [4. Architecture](#4-architecture)
- [5. The protocol layer](#5-the-protocol-layer)
- [6. The agent loop](#6-the-agent-loop)
- [7. Capabilities](#7-capabilities)
- [8. The browser stack](#8-the-browser-stack)
- [9. The web server](#9-the-web-server)
- [10. The web UI](#10-the-web-ui)
- [11. Voice and narration](#11-voice-and-narration)
- [12. Testing](#12-testing)
- [13. Website](#13-website)

Maintaining it: new information goes into the most specific chapter, not
the end of the file; a new cross-cutting feature earns its own chapter; a
chapter drifting past ~250 lines is a signal to split it into its own
file under `docs/`.

## 1. Overview

Syna is a terminal and web AI agent that answers user requests by driving an
LLM through an OpenAI-compatible endpoint (OpenRouter by default; Vercel AI
Gateway with Token Pass, OpenCode Go, OpenAI, Gemini's compatibility layer, a
local Ollama, or any custom `BASE_URL`) in a native tool-calling loop. Tool schemas are
generated dynamically from `tools.py` function signatures and docstrings.
When the model invokes tools, the agent executes the requested calls
sequentially; the first failing call stops the batch and remaining calls are
reported as `skipped` so that every `tool_call_id` receives a corresponding
result message. When the model emits no tool calls, its plain text response is
delivered to the user as the final answer.

Tool results reach the model as individual `role: "tool"` messages containing
`<result status=... exit_code=... saved_to=...>` elements with head-and-tail
truncated output; the full output of every call is saved inside the pod at
`/tool_outputs/` and its path is the `saved_to` attribute. Harness-originated
messages (corrective warnings, format errors, step-budget warnings, history
summaries) arrive wrapped in `<harness_notice>` tags. All system-originated
content is additionally framed by sentinel channels (see `channel.py`) so the
model cannot forge it.

Most tools execute inside a per-session Docker/Podman container (derived from
the `python:3.14-trixie` base image, managed through the `bollard` client),
giving the model a sandboxed Debian machine ("the pod") in which it can run
commands and create files with full root access. At server startup Syna
builds and caches a content-addressed `syna-pod` image with `git` and
`dnscrypt-proxy` preinstalled, so switching sessions does not repeat package
installation. If the build fails, pods fall back to the base image and the
existing install-on-start path.

The opt-in `--unleashed` launch mode is available on both `syna-cli` and the
`syna`/`syna-server` web entrypoints. It skips engine setup and container
lifecycle entirely, runs commands through the host's native shell from the
launch directory, and routes file, process, artifact, upload, and rewind
operations to the host. This mode has no container isolation. Its
mode-specific system prompt, tool schemas, compaction prompt, and harness
notices describe host paths and omit pod/Environment wording. Default mode
continues to use the container path.

## 2. Running and operations

- Web server & UI: `syna` (entry point `syna.server:main`, aliases: `syna-agent`,
  `syna-server`): FastAPI + WebSocket chat UI served from the bundled `chat.html`.
  Automatically opens the first-run setup wizard if setup is incomplete.
- CLI: `syna-cli` (entry point `syna:main`): interactive prompt `(Ask Syna):`,
  supports slash commands. Exits cleanly with guidance if configuration is missing.
  `syna-cli --unleashed` opts into direct host execution.
- Web server: `syna --unleashed` and `syna-server --unleashed` start the same
  UI without creating containers. Provider setup remains required; engine
  installation is not.
- Setup wizard: `syna-setup` (entry point `syna.setup:main`): starts the
  web server and opens the first-run wizard at `/setup`.
- Web UI sources live in `webui/` (see below); after editing them, regenerate
  the UIs with `python scripts/build.py`: `src/syna/assets/chat.html` and
  `src/syna/assets/setup.html` are generated files and
  must not be edited directly.
- CI (`.github/workflows/tests.yml`): every push and pull request runs the
  offline test suites on Python 3.12 in an isolated `SYNA_HOME` seeded with
  the bundled `config.json` and a dummy API key, skipping the browser and
  live-API suites, then gates on `ruff check` and `ruff format --check`.
- Install from PyPI with `uv tool install syna-agent` (or
  `pip install syna-agent`); for development, `uv sync`; Python >= 3.12
  required.

### Filesystem layout

Read-only assets (prompts, config defaults, web UIs, vendor files) are
bundled inside the package at `src/syna/assets/` and loaded through
`paths.py` (`importlib.resources`; `asset_path` / `read_asset_text`).
Everything the user writes lives in the Syna data home (`~/.syna`,
overridable with `SYNA_HOME`): `.env`, `config.json` (seeded from the
bundled defaults on first run), `syna.log`, session dumps, and the
`shared/` directory (created empty; see "Shared directory" below). In a
repository checkout the repo root acts as the data home so development
workflows keep working unchanged.

### Dependencies

- `openrouter`: model client with configurable timeout/retry.
- `python-dotenv`: loads `OPENROUTER_API_KEY` and model settings from `.env`.
- `httpx`: OpenRouter audio endpoints (speech transcription and synthesis),
  the OpenCode Go models list and usage meters, and the Vercel AI Gateway
  model catalog and Token Pass credit balance.
- `bollard` (>= 0.3.0): Docker/Podman container client used for the sandbox.
  Engine bring-up is bollard's domain: endpoint discovery, the Windows
  stale-socket self-heal, and the structured `EndpointDiscoveryError` all
  live there; the bollard project's own `docs/ARCHITECTURE.md` documents them.
- `playwright`, `camoufox`: browser-based web search and the persistent
  stealth browser session.
- `pillow`: image downscaling for the vision pipeline.
- `fastapi`, `uvicorn`, `python-multipart`: web server and uploads.
- `prompt_toolkit`: the CLI's live prompt — `patch_stdout` lets the worker
  thread print events while the user types, without clobbering the input
  line, on Windows and POSIX alike.
- `auto-self-update`: launch-time self-update for globally installed
  copies (see the section below).

### `src/syna/paths.py`

The filesystem layout module: `get_project_root()` (repo root, checkout
fallback), `get_data_home()` (`$SYNA_HOME` → repo root → `~/.syna`,
created and seeded with the bundled `config.json` on first run),
`asset_path(name)` / `read_asset_text(name)` for the bundled package
assets (real paths on disk; entered-and-kept contexts for zipped
installs).

### Launch-time self-update (the `auto-self-update` package)

Self-update is delegated to the `auto-self-update` dependency (the
single-file `selfupdate` module, published from the `Julynx/self-update`
repository). Each entry point calls `selfupdate.check("syna-agent",
enabled=load_auto_update_enabled())` as its first statement; True means
an updater was spawned and the caller exits immediately. The package
handles the PyPI check (4 s timeout, fail-open), checkout and ephemeral
`uvx`/`pipx run` detection, the installer-native upgrade command (uv
tool / pipx / pip), the detached updater process that waits for the
parent, upgrades, verifies the version advanced, and relaunches. Syna
adds only her own gates: the `auto_update` config key and
`SYNA_NO_AUTO_UPDATE` (`config.AUTO_UPDATE_ENV`), both read by
`config.load_auto_update_enabled()`, which fails closed on an unreadable
config. The settings-save restart sets `SYNA_NO_AUTO_UPDATE` before
re-executing: a restart is a settings reload, not a launch. The
restart's argv builder is the package's `relaunch_argv`.
`tests/test_selfupdate.py` covers the gate matrix, the restart
exemption, checkout gating end-to-end, and the relaunch fallbacks.

### `src/syna/setup.py`

First-run setup, shared by `syna-server` (which redirects `/` to the
wizard while setup is incomplete) and the `syna-setup` entry point.
Detection returns data, never raises: `detect_wsl` / `detect_podman` /
`detect_docker` / `detect_engine` (PATH probes plus `--version`). On
Windows the engine probes call `_refresh_path()` first, which merges the
registry PATH (user + machine) into the running process so an engine
installed mid-session is detected without an app restart. Installation is
best-effort per platform (`winget` on Windows, package managers
elsewhere) with the log tail returned for the wizard's error box; WSL
reports `reboot_required`. On Windows the engine installers verify the
outcome with a fresh detection (`_windows_engine_install`) instead of
trusting winget's exit code, which is non-zero for the localized
"already installed, no update" case. `write_env_file` merges keys into the data
home `.env`, clears the env cache, and invalidates the setup-check
cache; `endpoint_needs_key` parses the endpoint's host (a hosted URL
that merely contains "localhost" is not local) and exempts local hosts;
`setup_incomplete()` is cached briefly (`SETUP_CHECK_TTL_S`, invalidated
by every `.env` write) because it would otherwise spawn engine-probe
subprocesses on every page request; it
requires a key
unless local, an engine, and treats a missing MODEL as satisfied since
the runtime falls back to `config.DEFAULT_MODEL`; in unleashed mode both
it and `sanity_check()` bypass the engine entirely (`setup_incomplete()`
drops the engine requirement, `sanity_check()` reports the engine probe
as not needed without touching it). `sanity_check()` normally runs
the engine probe, brings the engine endpoint up through
`state.ensure_engine_ready()` (reporting a failure as data instead of
letting the user into the chat), and a one-token chat completion against
the configured endpoint. `config_status()` returns the stored API key
only in masked form (`mask_api_key`, head plus tail around an
ellipsis): the ellipsis is the protocol, and a submitted value equal to
the stored key's exact mask (`submitted_key_is_mask`) means "keep the
stored key", so the secret never round-trips through the browser.
`PROVIDERS` holds
the preset base URLs, key-page links, and
default models (OpenRouter, Vercel AI Gateway, OpenAI, Google Gemini,
OpenCode Go, Ollama), sourced
from the canonical constants in `config.py`.

## 3. Configuration

`.env` holds the secrets and model selection:

| Key                     | Purpose                                                                                                                                                                                                                                                                                                                                                              |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OPENROUTER_API_KEY`    | API key for the configured endpoint (any OpenAI-compatible provider's key goes here; the variable name predates multi-endpoint support).                                                                                                                                                                                                                             |
| `MODEL`                 | Main agent model (default `~z-ai/glm-flash-latest` on OpenRouter, `zai/glm-5.3-flash` on Vercel AI Gateway, when unset).                                                                                                                                                                                                                                             |
| `THINKING_EFFORT`       | Reasoning effort for the main agent requests. Unset, the default `medium` applies on OpenRouter and `high` applies on Vercel AI Gateway (every featured Token Pass model supports it); on other endpoints unset omits the field entirely (strict OpenAI-compatible endpoints reject it as an unknown parameter). An explicit value is always sent to any endpoint. |
| `BASE_URL`              | OpenAI-like endpoint URL (default `https://openrouter.ai/api/v1`; also Vercel AI Gateway (`https://ai-gateway.vercel.sh/v1`, including Token Pass), OpenAI, Gemini's compatibility layer, OpenCode Go (`https://opencode.ai/inference/go/openai/v1`), a local Ollama, or any compatible endpoint). Image generation and the speech tools are OpenRouter-only and report themselves as not configured elsewhere. Vercel AI Gateway carries a top-level `session_id` for session affinity and exposes Token Pass credit through the usage chip; on Go, chat requests additionally carry the `x-opencode-session` header. Every endpoint sends a `syna/<version>` user agent. |
| `STT_MODEL`             | Voice transcription model (default `google/chirp-3` when unset; gated by the `voice_enabled` toggle).                                                                                                                                                                                                                                                                |
| `TTS_MODEL`             | Speech synthesis model (default `google/gemini-3.8-flash-lite-tts` when unset; gated by the `voice_enabled` toggle).                                                                                                                                                                                                                                                 |
| `TTS_VOICE`             | Synthesis voice (default `Kore`).                                                                                                                                                                                                                                                                                                                                    |
| `TTS_RESPONSE_FORMAT`   | Speech endpoint response format (default `pcm`; raw samples are wrapped in a WAV container server-side). Some models, e.g. OpenAI TTS, also accept `mp3`.                                                                                                                                                                                                            |
| `IMAGE_MODEL`           | Image generation model for the `text_to_image` tool (default `google/gemini-3.1-flash-image` when unset; the tool only runs when the `image_generation_enabled` toggle is on).                                                                                                                                                                                       |
| `VERIFIER_MODEL`        | Reviewer model for the `review_work` tool (defaults to `MODEL`, then the default model, when unset).                                                                                                                                                                                                                                                                 |
| `VERIFIER_MODEL_EFFORT` | Reasoning effort for the reviewer request (default `high` on OpenRouter and Vercel AI Gateway when unset; on other endpoints unset omits the field, same gate as `THINKING_EFFORT`; an explicit value is always sent).                                                                                                                                                                     |
| `SPEECH_LANGUAGE`       | Spoken language hint for STT (default `en`).                                                                                                                                                                                                                                                                                                                         |

`assets/config.json` holds all runtime settings:

| Key                                 | Purpose                                                                                                                                                                                                                                                                       |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `timeout_ms`                        | Model request timeout (default 200000).                                                                                                                                                                                                                                       |
| `retry`                             | Backoff strategy for model requests.                                                                                                                                                                                                                                          |
| `max_command_output_chars`          | Elision budget for tool output: an explicit number wins; otherwise 30% of the model's context window in characters (4 per token), so one message never occupies more than 30% of the context. While the window is unknown, the configured `context_budget_tokens` (default 250000) stands in for it. The resolved window is recorded per turn thread, so concurrent sessions never share one budget. Characters for host-side tool results and bytes for `execute_command`. The full output remains available at the `saved_to` path. |
| `tool_call_timeout_s`               | Per-tool-call deadline (default 60). At the deadline the harness asks the call to stop through its cancel event and waits `max_cancel_wait_s` for it to exit; a call that ignores the stop is detached with a hung-call notice. See `parse.py`.                                                                                                |
| `max_tool_calls_per_reply`          | Per-reply tool-call cap (default 20, mirrored to the model in the system prompt's batching rule). A reply over the cap executes nothing: the kept calls are skipped with a corrective notice and the excess calls are dropped from history, so one degenerate reply cannot flood the context with result junk. See `parse.py` and `session.py`. |
| `web_search_timeout_s`              | Budget for one web search's engine chain (default 60, not Allegro-scaled). Enforced cooperatively: each navigation's timeout is capped by what remains of the budget, so expiry stops the chain within that navigation.                                                                                                                       |
| `browser_doh_uri`                   | The stealth browser's DNS-over-HTTPS resolver (default `https://dns10.quad9.net/dns-query`, Quad9's unfiltered endpoint; empty disables): encrypted DNS is immune to resolver-level poisoning, and Firefox reads HTTPS DNS records through it, so navigation upgrades to HTTP/3 where the site offers it (bypassing networks that reset TCP TLS by SNI) and ECH configs apply where published. `browser_doh_bootstrap` (default `9.9.9.10`) resolves the resolver's own hostname so a poisoning middlebox cannot redirect the DoH connection. TRR mode 2 falls back to native DNS when the resolver is unreachable. |
| `browser_launch_timeout_s`          | Budget for waiting on a stealth browser's cold start, the search browser and the tool browser alike (default 120, not Allegro-scaled): a cold start is startup, not tool work. The constructor runs in a helper thread, so an expired budget abandons the wait, not the launch; the helper keeps starting the browser for the next call.                                                                                                                  |
| `browser_command_timeout_s`         | Aggregate budget for one `browser` tool command (default 90, not Allegro-scaled): the command runs on the browser's loop raced against the harness's stop event, is cancelled when either limit arrives, and its session is discarded (reset-on-cancel) so the next call starts clean.                                                                                                                           |
| `max_cancel_wait_s`                 | Stop grace after a call's deadline (default 10): how long the harness waits for a stopped worker to exit before detaching from it.                                                                                                                                                                                                            |
| `command_timeout_s`                 | Per-`execute_command` timeout (default 50, kept below `tool_call_timeout_s`). The command is wrapped in `timeout -k 5` inside the pod so hangs are killed inside the pod, before the harness deadline; work longer than one call belongs to the `process` tool, as the system prompt documents.                                                               |
| `pod_doh_uri`                       | The pod's DNS-over-HTTPS resolver (default `https://dns10.quad9.net/dns-query`, Quad9's unfiltered endpoint; empty disables): a bootstrap script runs once on container creation, installs `dnscrypt-proxy`, points `resolv.conf` at it (the pre-DoH resolvers stay as fallbacks), and gives curl transparent HTTP/3 via `/root/.curlrc`, which races QUIC against TCP and falls back automatically for sites without h3. `pod_doh_bootstrap` (default `9.9.9.10`) is pinned inside the resolver stamp so a poisoning middlebox cannot redirect the DoH connection; a custom `pod_doh_uri` needs its provider's own bootstrap IP or an empty `pod_doh_bootstrap` (which makes the script emit a `bootstrap_resolvers` line instead). Any bootstrap failure leaves the pod on native DNS. |
| `pod_doh_bootstrap_alt`             | Secondary bootstrap IP (default `149.112.112.10`) registered as a second resolver entry on the same provider, so dnscrypt-proxy fails over when the primary anycast address is unreachable. Must belong to the provider in `pod_doh_uri`; empty disables the second entry. |
| `net_guard_doh_uri`                 | The browser guard's poison-check resolver (default `https://dns.google/resolve`, JSON DoH over HTTP/1.1; empty uses the system resolver): destination checks resolve through it first so a poisoning resolver cannot tilt the decision, with the system resolver as fallback, which is also the view the browser's TRR mode 2 falls back to. Its job is classification (private vs public vs unresolvable), not IP equality with the browser's own resolver. |
| `pod_memory_mb`                     | Pod memory ceiling in MB (default 8192). Protects the host from runaway processes inside the pod; does not restrict what the model may do inside it.                                                                                                                          |
| `pod_pids_limit`                    | Pod process-count ceiling (default 512), guarding against fork bombs.                                                                                                                                                                                                         |
| `process_max_runtime_s`             | Runtime cap of one detached pod process (default 1200), applied when a spawn omits `max_runtime_s`. Enforced pod-side by a `timeout` wrapper; a capped process exits with code 124.                                                                                            |
| `subagent_max_runtime_s`            | Runtime cap of one subagent turn (default 1800), applied when a spawn omits `max_runtime_s`. Enforced through the session's cancel event; the turn ends as "stopped by the runtime cap".                                                                                       |
| `max_subagent_depth`                | Subagent nesting levels allowed, counting main (default 3: main -> subagent -> sub-subagent; a sub-subagent cannot spawn further).                                                                                                                                            |
| `max_concurrent_subagents`          | How many subagents may run at once (default 4). A spawn beyond the cap is refused; spend protection.                                                                                                                                                                          |
| `wait_for_timeout`                  | Default deadline of one `wait_for` call (default 120). The wait follows its own budget (plus slack), not `tool_call_timeout_s`; on expiry it returns "still running", never an error.                                                                                         |
| `check_tail_chars`                  | How many characters of output `process check` and `wait_for` tail (default 4000).                                                                                                                                                                                             |
| `subagent_check_tail_chars`         | How many transcript characters a subagent check previews (default 1200). Whole JSON-escaped messages are denser than plain output, so the transcript gets its own smaller budget; the check text always points at the full transcript path.                                   |
| `max_steps_per_turn`                | Model requests allowed per turn (default 100). Before the cap, the model receives a wrap-up warning; past it, the turn ends with one final request reserved for a `respond` status report.                                                                                    |
| `step_warning_remaining`            | Remaining-steps count that triggers the wrap-up warning (default 20).                                                                                                                                                                                                         |
| `context_budget_tokens`             | The token budget a new session starts with (default 250000 when unset). On OpenRouter and Go it is only the pre-fetch value: a background fetch of the models list overrides it with 75% of the model's real context window once it lands, regardless of this setting. Endpoints without a models list and failed fetches keep this value. When exceeded, old tool outputs are elided first and summarization runs only if the budget is still exceeded. |
| `elide_keep_recent_messages`        | History messages kept untouched by output elision (default 12).                                                                                                                                                                                                               |
| `elide_keep_recent_tokens`          | Token cap on the recent elision window: the window shrinks until its contents fit, so a fresh ten-thousand-token output cannot make the immune window grow without limit. Zero disables the cap; the newest message always stays. Unset (auto, the shipped default) the cap is 10% of the budget in force floored at 40000, so it scales with the model's context; an explicit value wins verbatim. |
| `elide_interval_messages`           | History size at which lossless output elision runs on its own, instead of waiting for the token budget (default 30). Keeps prompts small through long runs; elided outputs remain readable in the pod at their `saved_to` paths.                                              |
| `elide_every_requests`              | Requests between batched elision passes once the message interval is reached (default 10). Batching keeps the conversation prefix stable between passes so the provider prompt cache stays warm; the token-budget path always elides immediately.                             |
| `elide_min_savings_tokens`          | Token saving a rewrite must reach before elision touches a message (default 250). Rewriting one message re-bills the whole cache suffix after it at the uncached rate, so a rewrite that saves a few dozen tokens is a net loss; when the tokens after the message are large the required saving additionally grows with them (suffix divided by the elision-cadence horizon, `context._rewrite_threshold`). The token-budget path ignores this threshold. |
| `elide_images`                      | Whether old image attachments are elided like old tool outputs (default `true`): the list-content message becomes a harness notice pointing at the pod file, gated by the same flat token-saving floor.                                                                          |
| `elide_keep_chars`                  | Half the character budget of a line-aware excerpt that stays in history beside the pointer (default 400, so 800 per excerpt; at 800 the excerpt keeps the line count and numbering of a typical numbered read). Keeps the shape of the result visible so the model recalls it without re-reading the file. |
| `elide_user_message_head_chars`     | How much of an archived large user message stays in history after elision (default 300); the rest is replaced by a pointer to the verbatim archive file.                                                                                                                      |
| `user_message_archive_min_chars`    | User message length at which the message is archived verbatim into the pod and annotated with its path (default 2000).                                                                                                                                                        |
| `user_messages_dest`                | Pod directory holding the archived user messages (default `/user_messages`).                                                                                                                                                                                                  |
| `verify_log_tail_chars`             | How many characters of the serialized conversation log the `review_work` reviewer receives (default 128000).                                                                                                                                                                  |
| `config_version`                    | Internal migration marker (currently 3), written by the bundled defaults and by the one-time config migration. Never hand-edit; the migration treats a pre-versioning file's exact old default `anthropic_cache_ttl: "5m"` as stale (restores `"1h"`), drops the retired `elide_min_chars` key, and upgrades a seeded `timeout_ms: 120000` to the new 200000 default, once per version stamp. |
| `enable_compaction`                 | Master switch for history compaction.                                                                                                                                                                                                                                         |
| `checkpoints_enabled`               | Master switch for the web UI's rewind checkpoints (default `false`): when on, the workspace is snapshotted before each user message and the undo buttons appear; snapshots carry some per-message delay, hence the settings dialog's wording.                                 |
| `auto_update`                       | Master switch for the launch-time self-update (default `true`): globally installed copies check PyPI on every launch and update automatically; `SYNA_NO_AUTO_UPDATE=1` overrides it. The mechanism lives in the `auto-self-update` dependency.                                 |
| `max_visible_tool_calls`            | UI limit on rendered tool rows.                                                                                                                                                                                                                                               |
| `tool_permissions`                  | Per-action-tool policy map (`allow`, `ask`, or `deny`), shared by normal and unleashed execution. Every action tool defaults to `ask`; Ask requires approval for each invocation, Allow runs it, and Deny returns a blocked-tool result. Workflow tools (`think`, `ask_user`, `wait_for`, `review_work`) are not gated. |
| `voice_enabled`                     | Voice category toggle (default `true`): off hides the mic, disables the top-bar voice icon, and makes the speech tools report themselves as unavailable.                                                                                                                      |
| `continuous_conversation`           | Hands-free voice mode (default `false`): in voice mode, the client reopens the microphone after each reply reaches the chat; applied through the settings GUI on Save and Restart.                                                                                            |
| `image_generation_enabled`          | Image generation toggle (default `false`): off makes `text_to_image` report itself as unavailable; on, the model may generate images.                                                                                                                                         |
| `log_file`                          | Log file name (written to the project root).                                                                                                                                                                                                                                  |
| `session_dump_file`                 | Per-session message dump file name template.                                                                                                                                                                                                                                  |
| `server_host`, `server_port`        | Web server binding.                                                                                                                                                                                                                                                           |
| `session_idle_timeout_min`          | Idle web sessions are reaped after this.                                                                                                                                                                                                                                      |
| `shutdown_graceful_timeout_s`       | Seconds the server waits for open connections on Ctrl+C before force-cancelling tasks and exiting (default 10). A lingering browser WebSocket can no longer make shutdown hang.                                                                                               |
| `upload_dest`                       | Default upload destination inside the pod.                                                                                                                                                                                                                                    |
| `voice.silence_timeout_ms`          | Mic silence that ends a voice recording.                                                                                                                                                                                                                                      |
| `voice.silence_threshold_dbfs`      | Loudness level treated as silence.                                                                                                                                                                                                                                            |
| `voice.max_recording_ms`            | Hard cap on one voice recording.                                                                                                                                                                                                                                              |
| `voice.narration_reveal_timeout_ms` | How long a narrated reply stays hidden while speech is being generated before its text is revealed anyway (default 30000).                                                                                                                                                    |
| `voice.voice_mode_on`               | Initial voice-mode state pushed to the client on every fresh session (page load, new chat, server restart). Accepts booleans and "true"/"false" strings; voice never persists across sessions.                                                                                |

The data-home `config.json` is seeded from the bundled defaults on first run
and is never re-merged with them afterwards. Upgrading the package therefore
does not change any value in an existing install: a changed default (for
example a recalibrated `context_budget_tokens`) must be applied by hand to
`~/.syna/config.json` (repo root in a checkout).

Static assets are bundled in `src/syna/assets/`: `prompt.md` (system prompt template
with the `{{CURRENT_DATE}}`, `{{COMMAND_TIMEOUT}}` and `{{MAX_TOOL_CALLS}}` placeholders
filled at build time; tool documentation is not duplicated into the prompt; the request's
tool schemas carry it), `verifier_prompt.md` (system prompt for the isolated
`review_work` reviewer), `compaction_prompt.md`, `host_runtime_prompt.md`
(host-only runtime instructions), `chat.html` and `setup.html`
(web UIs), and `vendor/` (markdown-it, KaTeX, fonts, icons, logo).

### Editing the system prompt or tool docstrings

The first rule of this work: when Syna misbehaves - wasted effort, lies,
loops, stalls, getting lost - the first suspect is our writing, not the
model. Tools are deterministic and mostly work fine; wrong behavior is,
unless evidence says otherwise, caused by the system prompt or a tool
call description confusing or misleading her. Find the exact point that
did it and rewrite it; adding new checks or new prompt text is the last
resort, not the fix. A tool call failing or succeeding when it should not
is different: a logic issue, fix the code. The full procedure and the
writing playbook live in `docs/prompt_doctrine.md`.

Prompt and tool-description additions are expensive and near-irreversible:
every token is paid on every request, and text accretes because additions
are easy to justify and nobody dares remove them. Before adding anything,
apply three tests: does the model have to know this? Will it matter over
50% of the time across a multitude of tasks? Can the model learn it
reliably from the tool's own output or trial and error? If a tool's output
already carries the information at the moment it matters, a note, an
error message, a ref, the description does not need it. Overspecific
examples and under-the-hood behavior notes belong here in the technical
description, not in the prompt or docstrings; those carry only the
contract the model must know up front: parameters, units, and
non-obvious constraints that output cannot teach.

### `src/syna/config.py`

Configuration and logging: `load_config()` (reads `assets/config.json` and
merges the bundled defaults under the user's file recursively; user
values win, and keys an older install's file lacks appear with their
default values, so new required keys added in an upgrade no longer crash
direct-indexing callers), `get_logger()` (file logger backed by a
`RotatingFileHandler`: `LOG_MAX_BYTES` per file, a couple of backups —
the log captures tool outputs and would otherwise grow without bound),
`_contained_data_home_path()` (a config-controlled file name such as
`log_file` or `session_dump_file` that resolves outside the data home
falls back to its default with a warning), `save_config()` (atomic
temp-plus-rename; an unreadable existing config is kept as
`config.json.bad` and the replacement is logged instead of silently
discarded),
`get_project_root()`, `normalize_base_url()`
and `is_openrouter_base_url()` (endpoint classification),
`is_vercel_ai_gateway_base_url()` (Vercel AI Gateway and Token Pass
endpoint classification), `default_model_for_base_url()` (endpoint-aware
fallback when `MODEL` is unset),
`sticky_routing_fields()` (per-endpoint-family cache-routing request
fields: `session_id` for OpenRouter and Vercel AI Gateway,
`prompt_cache_key` for OpenAI, nothing for strict custom endpoints), the
OpenCode Go endpoint family
`is_opencode_go_base_url()` and `opencode_session_headers()` (the
`x-opencode-session` header Go requires on every chat request, keyed by
the conversation's session id), and loaders for the
protocol limits the prompt and tools consume: `load_output_limit_chars()`
(head-and-tail cut), `load_command_timeout_s()` and
`load_tool_call_timeout_s()` (both subject to the Allegro scale), and the
unscaled web-search budgets `load_web_search_timeout_s()`,
`load_browser_launch_timeout_s()`, and `load_max_cancel_wait_s()`, the
browser's encrypted-DNS settings `load_browser_doh_uri()` and
`load_browser_doh_bootstrap()`, the pod's `load_pod_doh_uri()` and
`load_pod_doh_bootstrap()`, and the background-work budgets
`load_process_max_runtime_s()`, `load_subagent_max_runtime_s()`,
`load_max_subagent_depth()`, `load_max_concurrent_subagents()`,
`load_wait_for_timeout()`, and `load_check_tail_chars()`.

### `src/syna/runtime.py`

Stores the process-wide execution mode and launch-directory workspace.
Normal mode keeps the existing container-backed path. Unleashed mode resolves
relative paths from the captured launch directory, writes runtime artifacts
under its `.syna/` directory, uses PowerShell on Windows and `/bin/sh` on
POSIX, and provides cancellable host command and process-tree helpers.
Diagnostics land in the log: the resolved host shell path (once per
process) and each host command's exit code with its captured byte count
(too few bytes with a failure is what an empty tool result looks like
from the outside); `parse.py` adds a warning when a failed call
captured no output at all.

### `src/syna/permissions.py`

Defines the action-tool permission list, validates the saved per-tool map,
and supplies the default policy. Policies are shared across normal and
unleashed modes: `allow` runs the call, `ask` requests one-time approval, and
`deny` blocks it. New action tools must be added to `ACTION_TOOL_NAMES` and
the bundled `tool_permissions` defaults; workflow tools are not gated, and
an unlisted non-workflow tool (a forgotten registration) runs ungated
with a warning in the log.

## 4. Architecture

The package is organized into three subpackages layered over a shared
foundation; every cross-package import points downward, so there are no
import cycles.

- Foundation (package root): `config.py`, `paths.py`, `state.py`,
  `interaction.py`, `ask_utils.py`, plus the entry points
  (`__init__.py`, `__main__.py`, `server.py`, `setup.py`).
- `syna.protocol`: conversation wire format: channel sentinels, output
  bounding, context management, compaction, user-message archives,
  tool-call parsing, and schema generation.
- `syna.capabilities`: what the agent can do: the tool registry plus
  browser, web search, editing, vision, imaging, image generation,
  speech, verification tools, and the background-work layer (detached
  pod processes and subagents).
- `syna.conversation`: the agent loop: session orchestration and the
  interactive CLI with its slash commands.

Every module and the chapter that describes it:

| Module                                      | Described in                                           |
| ------------------------------------------- | ------------------------------------------------------ |
| `src/syna/__init__.py`                      | [The agent loop](#srcsyna__init__py)                   |
| `src/syna/ask_utils.py`                     | [The agent loop](#srcsynaask_utilspy)                  |
| `src/syna/capabilities/browser.py`          | [The browser stack](#srcsynacapabilitiesbrowserpy)     |
| `src/syna/capabilities/editor.py`           | [Capabilities](#srcsynacapabilitieseditorpy)           |
| `src/syna/capabilities/image_generation.py` | [Capabilities](#srcsynacapabilitiesimage_generationpy) |
| `src/syna/capabilities/imaging.py`          | [Capabilities](#srcsynacapabilitiesimagingpy)          |
| `src/syna/capabilities/net_guard.py`        | [The browser stack](#srcsynacapabilitiesnet_guardpy)   |
| `src/syna/capabilities/processes.py`        | [Capabilities](#srcsynacapabilitiesprocessespy)        |
| `src/syna/capabilities/rewind.py`           | [Capabilities](#srcsynacapabilitiesrewindpy)           |
| `src/syna/capabilities/subagents.py`        | [Capabilities](#srcsynacapabilitiessubagentspy)        |
| `src/syna/capabilities/speech.py`           | [Voice and narration](#srcsynacapabilitiesspeechpy)    |
| `src/syna/capabilities/tools.py`            | [Capabilities](#srcsynacapabilitiestoolspy)            |
| `src/syna/capabilities/verification.py`     | [Capabilities](#srcsynacapabilitiesverificationpy)     |
| `src/syna/capabilities/vision.py`           | [Capabilities](#srcsynacapabilitiesvisionpy)           |
| `src/syna/capabilities/web_search.py`       | [The browser stack](#srcsynacapabilitiesweb_searchpy)  |
| `src/syna/config.py`                        | [Configuration](#srcsynaconfigpy)                      |
| `src/syna/permissions.py`                   | [Permissions](#srcsynapermissionspy)                   |
| `src/syna/runtime.py`                       | [Runtime mode](#srcsynaruntimepy)                      |
| `src/syna/conversation/ask.py`              | [The agent loop](#srcsynaconversationaskpy)            |
| `src/syna/conversation/commands.py`         | [The agent loop](#srcsynaconversationcommandspy)       |
| `src/syna/conversation/session.py`          | [The agent loop](#srcsynaconversationsessionpy)        |
| `src/syna/interaction.py`                   | [The agent loop](#srcsynainteractionpy)                |
| `src/syna/paths.py`                         | [Running and operations](#srcsynapathspy)              |
| `src/syna/pod_io.py`                        | [Architecture](#srcsynapodiopy)                        |
| `src/syna/protocol/channel.py`              | [The protocol layer](#srcsynaprotocolchannelpy)        |
| `src/syna/protocol/compaction.py`           | [The protocol layer](#srcsynaprotocolcompactionpy)     |
| `src/syna/protocol/context.py`              | [The protocol layer](#srcsynaprotocolcontextpy)        |
| `src/syna/protocol/inspect_module.py`       | [The protocol layer](#srcsynaprotocolinspect_modulepy) |
| `src/syna/protocol/output.py`               | [The protocol layer](#srcsynaprotocoloutputpy)         |
| `src/syna/protocol/parse.py`                | [The protocol layer](#srcsynaprotocolparsepy)          |
| `src/syna/protocol/tool_schemas.py`         | [The protocol layer](#srcsynaprotocoltool_schemaspy)   |
| `src/syna/protocol/user_messages.py`        | [The protocol layer](#srcsynaprotocoluser_messagespy)  |
| `src/syna/server.py`                        | [The web server](#srcsynaserverpy)                     |
| `src/syna/setup.py`                         | [Running and operations](#srcsynasetuppy)              |
| `src/syna/state.py`                         | [Architecture](#srcsynastatepy)                        |
| `src/syna/windows_console.py`               | [Running and operations](#srcsynawindows_consolepy)    |
| `webui/`, `scripts/build.py`                | [The web UI](#10-the-web-ui)                           |
| `tests/`, `evals/`, `mock/`                 | [Testing](#12-testing)                                 |
| `website/`                                  | [Website](#13-website)                                 |

### `src/syna/pod_io.py`

Serialized container I/O: one lock around every bollard call.

Bollard's client multiplexes all container calls (exec, copy in either
direction, stop, remove) over one persistent HTTP connection, and
concurrent calls corrupt it (`CannotSendRequest` mid-request, observed
live). `pod_exec`, `pod_copy_to`, `pod_copy_from`, and the generic
`pod_call` wrap every container API call in the codebase; nothing may
call the container object directly. The lock is a leaf in the lock
order: the background registry lock is always taken before it, never
after.

### `src/syna/state.py`

Global Docker client plus per-thread container registry and per-call context.

- `register_container` / `unregister_container` / `get_registered_container`
  bind a container to the calling thread (each web session worker thread binds
  its own).
- `get_container()` returns the thread's container, falling back to a lazily
  created shared one for host-side use (CLI commands); the shared pod's
  creation runs under `_init_lock` (reentrant, because
  `create_container` re-enters through the client init and the self-heal)
  so two cold-starting callers cannot leak a duplicate pod; in unleashed
  mode it
  raises, because no container exists. The module also carries the
  `runtime_key` thread-local (`set_runtime_key` / `get_runtime_key`)
  propagated by `parse.py`'s tool-worker dispatch so host registries are
  namespaced per conversation.
- `create_container()` runs the pod with `HostConfig` from
  `build_pod_host_config()`: the init process (`Init`) reaps orphaned
  background processes, and `Memory` / `PidsLimit` ceilings (`pod_memory_mb`,
  `pod_pids_limit`) protect the host from runaway work inside the pod
  without restricting what the model may do there. Right after start,
  `pod_init.run_pod_init_steps()` runs the pod's initialization scripts
  and blocks until they finish (one asset script per entry in the step
  registry; each step logs its duration and fails open): the scripts
  travel base64-encoded and their env values are `shlex.quote`d, so a
  config-controlled value cannot break out into the surrounding
  `bash -c`; the DoH step
  uses the preinstalled `dnscrypt-proxy` (installing it only when missing),
  points the pod resolver at Quad9's unfiltered endpoint over HTTPS
  (`pod_doh_uri`, `pod_doh_bootstrap`, `pod_doh_bootstrap_alt`, pinned inside
  dnscrypt stamps), and enables transparent HTTP/3 for curl, and the rewind
  step uses the preinstalled git and prepares the shadow
   snapshot store the web UI's rewind feature snapshots the workspace
   with (git dir `REWIND_SNAP_DIR`, work tree `REWIND_SNAP_ROOT`, both
   under `pod_init`); each step's result is recorded per pod
   (`record_init_results` / `init_results_for`) so features can gate on
   what went active, and is forgotten at pod destruction.
   `pod_init.copy_shared_dir()` then copies
  the user's shared directory (next section) into the pod and, when the
  caller passed a `shared_copy_sink`, hands it the copy report so a UI
  can tell the user what landed.
- Shared directory (`pod_init.shared_dir_report`,
  `copy_shared_dir`, `shared_copy_notice`): `<data home>/shared`
  (`~/.syna/shared` on an installed package) is created empty when
  missing and copied entry by entry into `/workspace/shared` at pod
  initialization, so every new chat starts with the user's shared
  files. It fails open like the init steps: a failing entry is logged
  and skipped, a dead pod skips the copy, and the chat notice
  (`Loaded N dirs/files/items from <host path>.`, with a host path under
  the user's home shown as `~`) lists only what actually landed. When the
  directory is empty or
  absent nothing is copied, no notice is pushed, and the system
  prompt's Environment bullet is dropped entirely (the prompt names the
  pod path and warns that a credential found there enables an action
  but never authorizes it; it exists only while the user has shared
  content, so prompts stay identical otherwise for cache stability).
- Self-heal: a connection-level failure from `run_container` (dead pipe,
  closed socket; the engine quit or the host slept mid-session) triggers
  one client reset (`_reset_dead_client`, also the body of
  `close_docker_client`) and re-init through bollard's discovery, then a
  single retry; other errors propagate unchanged. The heal covers
  container creation: a session whose engine dies mid-turn keeps failing
  its `execute_command` calls until the next turn that (re)creates a pod;
  the per-call errors are still honest and a fresh session self-heals.
- Per-call context (thread-locals, set inside the tool worker thread by
  `execute_tool_with_timeout`): `set_call_output_path` /
  `get_call_output_path` carry the `/tool_outputs/` path where the current
  call's full output belongs, `set_last_exit_code` / `pop_last_exit_code`
  carry the exit code `execute_command` reports back to the result protocol,
  `set_file_fingerprint` / `pop_file_fingerprint` carry the content digest
  of a viewed file version for repeated-call detection, and
  `set_cancel_event` / `get_cancel_event` carry the event the harness
  sets when the call passes its deadline (a tool that honors it stops
  promptly and raises `ToolCancelled`).
- `next_call_index()`: monotonically increasing counter used for the
  zero-padded `/tool_outputs/NNNN_tool.txt` file names.
- `init_docker_client` / `close_docker_client` manage the global client
  lifecycle; `reset_shared_container` destroys the shared pod so the next
  `get_container()` lazily starts a fresh one (CLI `/newchat`).
- `ensure_engine_ready()` verifies the engine endpoint end to end by
  constructing a bollard client, whose discovery brings the Podman machine
  up (starting it, initializing it first when it does not exist, and
  restarting a registered machine whose endpoint never came up) whenever
  no pipe/socket is reachable. The wizard's sanity check uses it, so a
  machine that was installed but never initialized fails (and self-heals)
  during setup instead of at the first tool call. Bollard 0.3.0 keeps its
  wire logger (`bollard.wire`) quiet by default, while its operational
  messages stay visible in the syna log.
- Windows engine bring-up self-heals the stale forwarding sockets
  (`containers/podman#29971`) inside bollard's machine bring-up
  (`bollard.engine.heal_stale_engine_sockets()`, run at the start of
  every `_bring_up_podman_machine()` attempt): rebooting with the
  Podman machine running leaks its zero-byte API socket under
  `<temp>/podman/`, and every later forwarder start dies binding it,
  leaving the machine running with no API endpoint. Running the heal
  there — serialized with the bring-up it protects, and never on
  constructions that find a live endpoint — stands down whenever an
  engine endpoint is reachable (including a live
  `DOCKER_HOST`/`DOCKER_SOCK`) or the forwarder's PIDs cannot be
  determined; an orphaned `win-sshproxy` found with no reachable pipe
  is stopped with `taskkill` first, then the sockets are removed. It
  never deletes a socket whose owner it cannot identify.
- `engine_error_text()` shapes bollard's structured
  `EndpointDiscoveryError` for the user: the actionable detail
  (`last_failure`, what the last bring-up attempt said) leads, and the
  generic virtualization advice — rarely the cause on WSL setups,
  where the machine runs but the forwarder does not — is dropped.
  Used by the server's container-start failure push and the setup
  wizard's sanity check; other exceptions pass through unchanged.
- `init_docker_client` is serialized with a lock: concurrent sessions wait
  for one in-flight bring-up instead of racing it, and a failed
  constructor rolls the init state back so the next call retries instead
  of finding the half-initialized leftovers forever.
- Session workers survive container-creation failure (`_start_container`
  pushes the error and retries on the user's next message) and push a
  "Starting the container engine..." status while bring-up runs, so the
  window without a container is visible in the UI.

### Concurrency model

- CLI: one thread; tools run in short-lived daemon threads created by
  `parse.py` to enforce each call's deadline: at the deadline the harness
  asks the call to stop and waits for it to exit, so the conversation never
  advances past a call that is still running (only a worker that ignores
  the stop request is detached). The worker thread
  inherits the container binding, the question responder, the
  `review_work` conversation-log provider, and the call's
  output path, and reports the tool-recorded exit code back to the parser.
- Web: each session has one worker thread that owns its container and runs
  turns sequentially; tools inside a turn run in per-call daemon threads that
  inherit the session's container binding and responder. A call that honors
  its stop request ends within the stop grace and delivers its real outcome;
  a user stop (Ctrl+C, the web Stop button, or session teardown) now reaches
  the running tool's cancel event directly, so cooperative tools unwind
  immediately instead of waiting for the call deadline; only a worker that
  ignores the stop is detached and keeps running until
  the call completes (for container commands the model can terminate them
  with a follow-up `execute_command` since they run as real processes inside
  the pod; the browser tool answers a mid-flight cancellation by discarding
  its shared session instead). A pending `ask_user` question
  blocks both the tool worker and the turn thread indefinitely, by design,
  until the user answers or stop/new-chat/teardown releases the pending
  question with a cancellation sentinel. "Send now" crosses threads in the
  other direction: the WebSocket handler thread moves the item out of the
  inbox into the session's lock-guarded injection list, and the turn loop
  drains it at its next request boundary; the only shared mutable state is
  that list plus the condition-guarded inbox deque.

### Prompt caching and prefix stability

Agentic loops resend the full history on every step, so provider-side
prompt caching is the largest lever on cost and latency. Syna's approach,
in four parts:

1. **Routing keys per endpoint family** (`config.sticky_routing_fields`):
   OpenRouter and Vercel AI Gateway requests carry a top-level
   `session_id` (the session's client id), which activates provider
   sticky routing and session affinity from the first request: every
   request of a conversation lands on the provider holding the warm
   cache. OpenAI endpoints carry `prompt_cache_key`, the documented
   equivalent. OpenCode Go routes through HTTP instead:
   every chat request carries the `x-opencode-session` header
   (`config.opencode_session_headers`) with the same session id, which
   Go requires for its routing and abuse monitoring; its request body
   stays free of routing fields. Other custom `BASE_URL`s carry neither
   body fields nor the header: strict OpenAI-compatible servers reject
   unknown top-level
   fields with a 400 (the same failure mode the ungated `reasoning`
   object had), and they still benefit from automatic prefix caching.
2. **Explicit opt-in for providers that need it**
   (`config.cache_control_fields`): most providers cache automatically,
   but Anthropic does not - without an explicit opt-in a Claude
   conversation gets zero prompt caching. Anthropic models on OpenRouter
   therefore carry a top-level `cache_control: {"type": "ephemeral"}`,
   which enables Anthropic's automatic mode: the breakpoint sits on the
   last cacheable block and advances as the append-only history grows.
   Cache reads cost 0.1x input; writes 1.25x (5-minute TTL) or 2x with
   the default `anthropic_cache_ttl: "1h"` - the hour suits this
   workload because agent turns routinely pause longer than five
   minutes between requests (pod commands run up to twenty, browser
   sessions and subagents longer still), and after a 5-minute expiry
   the whole conversation prefix re-bills at 1x: one avoided re-bill
   pays the write premium many times over, while sessions that stay
   under five-minute gaps pay at most the premium on prefixes they
   would have re-written anyway. An explicit `"5m"` opts out. Existing
   installs carry the seeded `"5m"` in their data-home config.json,
   where a merge cannot flip a default (user values win), so a one-time
   config migration (the `config_version` marker) upgrades the exact
   stale default to `"1h"` on first run after upgrading; a user who
   deliberately wants 5m re-sets it afterwards and the migration never
   touches it again. Version 3 applies the same stale-default treatment
   to the model-request timeout: the requests are not streamed, so a
   long final answer on a large prompt can legitimately exceed the old
   120 s read timeout (a real run dead-ended on exactly that), and the
   migration upgrades a seeded `timeout_ms: 120000` to 200000 on first
   run after upgrading; an explicitly different value is a user choice
   and survives. Each version's work runs only for files stamped below
   it, so re-set values alongside a current stamp stay put. Every
   other model gets no field: it would
   be dead weight at best on automatic-caching providers, and a 400 on
   non-OpenRouter endpoints (the gate is endpoint- and model-scoped).
3. **Prefix stability**: provider caches match the request prefix byte
   for byte, so the common path is strictly append-only, pinned by
   `test_request_prefix_is_stable_across_steps`. The documented
   invalidation events are the deliberate ones: batched elision passes
   (every `elide_every_requests` requests), compaction, and the
   purge-after-repair splice. The system prompt changes only across
   days (`{{CURRENT_DATE}}`), never between requests of a session.
4. **Measurement**: per-response cached-token counts are logged on every
   request and aggregated into one session-end summary line (requests,
   prompt tokens, cached tokens, hit ratio), repeated every
   `CACHE_SUMMARY_INTERVAL_REQUESTS` (20) requests without resetting the
   totals, so a cache-hostile pattern shows up mid-session. A low ratio
   on a long session points at something repeatedly invalidating the
   prefix; that measurement decides whether elision cadence constants
   ever need tuning. The estimator's raw guess is logged against the
   real prompt tokens of the same request whenever the correction
   factor moves, so estimate drift is visible in the same log.

## 5. The protocol layer

The conversation wire format shared by every interface: how
system-originated content is framed so the model cannot forge it, how
tool output is bounded and persisted, how history stays inside its
budget, and how tool calls are parsed, validated, and turned into
schemas.

### `src/syna/protocol/channel.py`

System and agent communication channel separation using Unicode sentinels:
`SENTINEL_OPEN = "\uE000"`, `SENTINEL_CLOSE = "\uE001"`. System-originated
messages (tool results, harness notices, compaction summaries) are wrapped via
`wrap_channel(kind, body)`; kinds in use are `TOOL_RESULTS`, `HARNESS_NOTICE`
and `COMPACTION`. `harness_notice(text)` wraps a message body in the
`<harness_notice>` tags the system prompt describes. Any assistant response
containing reserved Private Use Area sentinels (U+E000 to U+E0FF) raw or as
unicode escapes is intercepted by the sanitization gate before entering
history, defanged, and rejected as channel impersonation. `escape_channel_text`
additionally neutralizes the literal `<tool_results>` / `<result>` /
`<harness_notice>` marker strings inside untrusted tool output before it is
embedded in a result block, so web content cannot forge the framing.

### `src/syna/protocol/output.py`

Cleaning and bounded rendering of tool output shown to the model:
`strip_ansi_escapes`, `collapse_progress_lines` (carriage-return progress
updates reduce to their last segment; Windows `\r\n` line endings are
normalized first, so a line-ending carriage return is never mistaken for a
progress update — without that, every line of PowerShell output collapsed
to an empty result), `head_and_tail` (line-aware elision within a character
budget: the middle of the longest lines is cut first, each cut line keeping
at least `MIN_LINE_STUB_CHARS` characters on each side of the
`[... truncated ...]` marker, so line count and numbering survive; when
trimming every line still cannot fit, the excerpt falls back to cutting the
middle of the whole text, with the omission marker counted against the
budget and the `saved_to` pointer attached in either
case), and `bounded_output` (cleaning plus elision plus an explicit
`(no output)` placeholder for empty results). Harness annotation markers
follow one grammar across the codebase: square brackets, ellipsis dots
inside the brackets for an omission inside preserved text
(`[... truncated ...]`, `[... N characters omitted ...]`, `[... N bytes
omitted ...]`), no dots for a whole-item replacement header or pointer
line (`[output elided; full text in <path>]`, `[image elided; ...]`,
`[full text in <path>]`), and the pointer phrase `full text in <path>`
everywhere.

### `src/syna/protocol/context.py`

Token estimation and elision for context management:
`estimate_tokens` / `estimate_history_tokens`: a script-aware heuristic
(about 1.5 characters per token for CJK scripts and fullwidth forms, 4
for everything else; measured against the o200k tokenizer it tracks real
counts within about 6% on Chinese, Japanese, and Korean samples, where a
single global ratio would underestimate CJK-heavy text by roughly 2.5x;
deliberately no tokenizer dependency). List content (image messages from
`inspect_image`) contributes its text parts plus the message's recorded
`image_tokens` estimate instead of the base64 character count,
`elide_tool_outputs`: replaces old result
outputs that carry a `saved_to` path with a one-line pointer to the pod
file, leaving the system message, the most recent messages, and anything
unrecoverable untouched, and `elide_archived_user_messages`, which
replaces old archived user messages (marked by `user_messages.py`, and
only when the marker carries the session's archive id) with
a head excerpt of `elide_user_message_head_chars` characters plus a
pointer to the verbatim archive file. Both passes are idempotent.

### `src/syna/protocol/compaction.py`

History-compaction support: loads the compaction prompt (in unleashed
mode its pod wording is rewritten host-side, with the catch-all
`pod -> host` replacement applied on word boundaries so words like
"podman" survive), renders history as a
labeled transcript (`[pinned user request]`, `[user]`, `[tool_results]`,
`[harness_notice]`, `[assistant]`, `[previous summary]`), and builds the
summarization request. The first real user message is kept verbatim in history
after compaction and is additionally shown to the summarizer as the
`[pinned user request]` block, so summaries represent the user's request
faithfully instead of inferring the task. Compaction summaries are wrapped
with the `COMPACTION` sentinel channel and `<harness_notice>` tags
(`format_compaction_message`) and detected via `is_summary_message` so
repeated compactions merge rather than duplicate. Image messages from
`inspect_image` are flattened to their text note plus an
`[image: path]` placeholder: the summarizer reads where each image came
from without receiving its bytes.

### `src/syna/protocol/images.py`

The shared pieces of `inspect_image`'s history attachments:
`image_token_cost(width, height)` estimates an attached image's token
cost from its dimensions (about 750 pixels per token) for context
budgeting, and `redact_image_data(text)` replaces image data URLs in
serialized payloads with a size placeholder, keeping session dumps and
the reviewer's log tail small.

### `src/syna/protocol/user_messages.py`

Verbatim read-only archives of large user messages inside the pod. When a
message is at least `user_message_archive_min_chars` long,
`archive_user_message(text, container, seq)` writes it to
`<user_messages_dest>/NNNNNN.txt` (host temp file → `copy_to`, written
as bytes so text-mode newline translation cannot corrupt the verbatim
copy, then `chmod 444`; the model has root, this is an integrity
barrier, not a security boundary) and the history copy is annotated with
the archive path via `USER_MESSAGE_MARKER_TEMPLATE`; the marker carries
a per-session random archive id (generated in `session.py`), and
`ARCHIVE_MARKER_PATTERN` is what `context.py` elides against: a marker
with a foreign id is a quotation, not an archive, and is left alone. Any
failure is logged and returns None so a broken archive never blocks the
turn.

### `src/syna/protocol/parse.py`

Tool-call parsing and execution under native OpenRouter tool calling.

- `build_signature(tool_name, tool_arguments)`: one-line python-like
  rendering of a call.
- `load_tool_call_timeout()`: configured `tool_call_timeout_s` (default 60).
- `_unpack_tool_call(raw_call)`: extracts call ID, tool name, decodes JSON
  arguments string or dict, and reports argument decoding errors. When a
  strict parse fails, a repair pass retires the double-escaped-quote
  serialization some models emit (`\\"` where `\"` belongs, observed with
  GLM Flash): it only fires on an already-failing payload, logs when it
  repairs, and unrepairable errors quote the raw arguments around the
  failure position so self-correction is one-shot.
- `ParseOutcome(structural_error, outputs, warnings, think_signatures, tool_cap_dropped)`: returns
  `outputs` carrying one entry per processed call in reply order, including
  skipped calls; entries for calls that never reached dispatch carry `"error": True`
  and `"status": "error"` (or `"skipped"`). Executed entries carry `"call"`
  (position), `"tool_call_id"` (matching the provider ID), `"status"`
  (`ok` / `error` / `timeout` / `skipped`), `"exit_code"`, and `"saved_to"`.
  A dict tool return carrying the reserved `image` key (`inspect_image`)
  moves the payload into the entry's `"image"` field and its `note` into
  the result text, so image bytes never pass through tool output, UI
  events, or logs. A reply with more calls than `max_tool_calls_per_reply`
  executes nothing: the list is truncated to the cap, every kept call is
  skipped with the cap notice, and `tool_cap_dropped` reports how many
  calls were cut, so the session can drop them from history.
- Sequential execution with stop-on-first-failure: an invalid argument,
  unregistered tool, raised exception, timeout, or non-zero command exit
  marks the rest of the batch `skipped`. Every call receives a result row so
  every `tool_call_id` receives a matching result message. `think` produces
  a `(noted)` tool result and reports its signature via `think_signatures`.
- **Permissions:** action tools use the validated `tool_permissions` map.
  `allow` dispatches directly, `deny` returns an error without executing,
  and `ask` calls the interface responder before dispatch; no responder is
  fail-closed. `interaction.ask()` serializes prompts within an interface,
  and the WebUI receives persistent `interaction_request` /
  `interaction_resolved` events so pending approvals survive a reload.
- Browser command failures (`browser` views starting with "ERROR:")
  record exit code 1, so they surface as `error` rows and stop the batch;
  `read_file`/`edit_file` translate Docker 404s into clean "No such file or
  directory" errors with exit code 1, while other Docker errors propagate
  unchanged.
- `execute_tool_with_timeout(tool_name, tool_arguments, timeout_s,
output_path)`: runs the tool in a daemon worker thread, propagating the
  calling thread's registered container, question responder, conversation-log
  provider (`review_work`'s reviewer snapshot), subagent nesting level,
  the call's output path, and
  the call's cancel event into the worker (all thread-locals), and reports
  back the tool-recorded exit code and file fingerprint. The worker
  thread exists to enforce the call's deadline, not to let the conversation
  move on while work continues:
  the model never sees a result while the call is still running. The wait
  watches the tool's completion, its deadline, and the session's turn cancel
  event together; a turn cancellation (Ctrl+C, the web Stop button, teardown)
  sets the call's cancel event immediately and waits up to
  `max_cancel_wait_s` for the worker to exit before raising `ToolCancelled`
  out of the batch, so a long-running tool can no longer delay stopping a
  turn until its own deadline. A worker that ignores turn cancellation past
  the grace is detached and logged. At the deadline the harness sets the
  cancel event and waits up to
  `max_cancel_wait_s` for the worker to exit; a worker that exits within the
  grace delivers its real outcome (a late completion is a result, a failure
  is an error, and a `ToolCancelled` exception becomes the deadline notice:
  "stopped after N seconds, nothing is running in the background"), while a
  worker that ignores the stop request is detached with the hung-call notice
  ("may still be running in the background"), an anomaly, not the normal
  timeout. For `execute_command` the hung notice additionally names the
  command runtime the tool itself enforces (`command_runtime_limit_s`), so a
  hung call is understood as the container or host process having stopped
  responding.
  `ask_user` and `review_work` are dispatched with a `None` deadline so a
  pending question never expires, and the reviewer request is bounded by the
  model client's own timeout/retry policy instead; the turn cancel event
  still interrupts either.
- `call_deadline_s(tool_name, tool_timeout_s, tool_arguments)`; the per-call
  deadline:
  `tool_call_timeout_s` for regular tools (subject to the thread's Allegro
  scale), `None` for `ask_user`/`review_work`, and for the self-timed tools
  their own worst-case composition: `web_search.search_deadline_s()` (the
  pacing lock's wait cap for any searches queued ahead of it plus the
  searcher's own budget and slack), `browser.browser_deadline_s()` (the
  launch budget plus the command budget and slack), and
  `processes.wait_for_deadline_s(tool_arguments)` (the call's own
  `max_wait_s` or the configured `wait_for_timeout`, capped, plus slack so
  the tool's graceful "still running" return wins over the harness stop),
  bug guards that only
  fire when the tool's internal enforcement has failed, never the routine
  limit.
- `_persist_tool_output(output_text, saved_to, persist_outputs)`: saves
  host-side tool output (web tools, file tools, ...) into the pod at
  `/tool_outputs/` via `copy_to` and chmods the file read-only;
  `execute_command` writes its own file
  pod-side instead. Web sessions persist through the thread's bound
  container; CLI sessions opt in via `persist_outputs` and use the shared
  pod. When no container can be used (unit tests, persistence errors) the
  output is still delivered; only the `saved_to` attribute is dropped.
- Output shown to the model is cleaned (ANSI stripped, progress lines
  collapsed, empty -> `(no output)`, or `(exit N, no output)` when the
  tool recorded an exit code) and elided line-aware at
  `max_command_output_chars`.
- `parse_and_execute_tools(tool_calls, on_tool_event, echo_errors,
tool_timeout_s)`: validates arguments against declared signatures; emits
  `started` / `finished` / `error` / `skipped` events with `tool_call_id`,
  `raw` JSON, and parsed `arguments` for front-end call details; `failed=True` is
  passed on finished events for failed runs so the UI can style them.
  The signature metadata (`_tool_signatures`) is an `ast` parse of
  `tools.py` cached for the process lifetime, not re-parsed per call.

### `src/syna/protocol/inspect_module.py`

Extracts function names, docstrings and argument metadata via `ast`; used to
generate request-time tool schemas and to validate tool call arguments in
`parse.py`. Each argument carries its name, type annotation, whether it has a
default, and the default's source text.

### `src/syna/protocol/tool_schemas.py`

Generates OpenRouter/OpenAI-compatible tool definitions from `tools.py` via
`ast` function metadata. Converts Python type annotations to JSON Schema
properties (`str` -> `string`, `int` -> `integer`, `list` -> `array`, `dict` -> `object`),
excludes defaults from `required`, and parses `- `arg` (type, required): ...`
docstring lines into property descriptions while stripping them from the tool
description. `get_tool_definitions()` returns the schemas for all registered
tools. Note: any `- `-prefixed docstring line is treated as an argument
description, so non-argument bullet lists in tool docstrings must use `* `
bullets (see `browser`) or they are pulled out of the tool description.
With `unleashed=True`, the schemas describe native host-shell execution,
host paths, and host artifacts without pod/Environment references; the
default schemas remain the docstrings as written. The `execute_command`
`&&` wording matches the resolved shell: with pwsh 7 or POSIX `sh` it
promises `&&`, and on a Windows host with only PowerShell 5.1 it says to
chain with `;` instead (the same conditional bullet is injected into the
host runtime prompt).

## 6. The agent loop

The turn lifecycle shared by the CLI and the web UI: `session.py` owns
the loop, `ask_utils.py` sends the model requests, and
`interaction.py` bridges the `ask_user` tool to the host interface.

### `src/syna/conversation/session.py`

`AgentSession`: the shared conversation loop for CLI and web.

- Module import relaxes the typed SDK's `system_fingerprint` requirement
  (`_relax_chat_fingerprint`): OpenCode Go omits the field from every
  chat response, which failed each request at unmarshalling after it
  had already succeeded on the wire; Syna never reads it, so the field
  becomes optional and a present value still parses unchanged.
- `create_model_client()` instantiates the OpenRouter SDK client with
  the configured timeout/retry and names it in the user agent
  (`syna/<version>`): OpenCode Go refuses generic SDK user agents, and
  an honest agent name is right on every endpoint.
- Builds the system prompt from `assets/prompt.md`: fills `{{CURRENT_DATE}}`
  and `{{COMMAND_TIMEOUT}}`. Tool documentation is not injected into the
  prompt; the request's tool schemas are the single copy. In unleashed
  mode, `host_runtime_prompt.md` replaces the container runtime
  instructions, and the prompt and schemas use host paths and wording.
  With `build_prompt(allegro=True)` the configured command timeout is
  reported halved; the prompt text itself does not change (the speed
  guidance lives in the base prompt). Runtime enforcement applies its
  own bounds.
- `set_allegro(enabled)` applies the Allegro profile and rewrites the
  system message in place, only on an actual change: a no-op leaves the
  provider prompt cache untouched, a real mode change invalidates it
  once. The profile: thinking effort becomes the faster of (user
  setting, `'low'`, OpenRouter only: custom endpoints and faster user
  settings are left alone), `request_delay` halves, `max_steps_per_turn`
  halves with `step_warning_remaining` clamped to half the halved
  budget. Sessions start in normal mode.
- `run_turn` wraps the turn in the thread-local timeout scale
  (`config.set_timeout_scale`): in Allegro, `load_command_timeout_s` and
  `load_tool_call_timeout_s` halve at enforcement time for exactly the
  turn's duration on the worker thread, with no cross-session leakage.
- Loads dynamic tool schemas via `get_tool_definitions()` from
  `tool_schemas.py`, filtered through the constructor's `excluded_tools`
  (the subagent capability hides `ask_user`, the media generators, and
  `review_work` from its workers).
- `run_turn(query)` requests model responses via `ask_question` with native `tools`
  and `tool_choice="auto"`. When the model returns a plain text response without
  tool calls, the content is delivered to the user via `model_message` and the turn
  completes.
- **Group-atomic self-cleaning history**: malformed tool attempts, their
  resulting tool messages, and corrective `HARNESS_NOTICE` warnings remain in
  history during retries (streak counter capped at `MAX_NO_TOOL_RETRIES = 3`).
  The moment a subsequent reply successfully executes a tool call (or finishes),
  all preceding consecutive failed attempts and notices are spliced out of
  `self.messages`, preventing the model from replicating its mistakes without
  leaving dangling tool call IDs. Compaction never summarizes this pending
  junk: `_select_compactable` excludes it by identity, so a failure flood
  that trips the message-count trigger is dropped from history without
  reaching the summarizer, and the purge list survives compaction.
- **Per-reply tool-call cap**: a reply with more calls than
  `max_tool_calls_per_reply` executes nothing (parse.py truncates and
  skip-marks the kept calls); run_turn then drops the excess calls from
  the history copy of the reply and sends a cap-specific corrective
  notice, with an extra line when the reply was cut off at the output
  token cap (the `_capped` flag from ask_utils). The same drop runs on
  the internal-batch-error path, so an abnormal exit cannot leave the
  full oversized call list behind for `_close_tool_call_group` to
  answer. A plain-text reply cut off at the cap is delivered and
  followed by a continuation notice: the turn continues instead of
  ending mid-sentence.
- **Closed tool-call groups**: providers reject requests containing assistant
  tool_calls without matching results, so `_close_tool_call_group` answers
  any call left hanging by an abnormal exit: user interruption mid-batch,
  an internal batch error, or a stray call beside the final status report,
  with synthetic `skipped` results, and fills in missing call ids in place.
  Tool-call ids absent from a provider reply are synthesized at the source
  (`ask_utils.py`) and in the parser backstop, keeping every pair consistent.
- **Sentinel channel separation**: tool results are appended as individual
  `role: "tool"` messages wrapped with `format_tool_result_content` on the
  `TOOL_RESULTS` channel: containing a `<result>` element with status, exit code,
  and pod path, corrective warnings, file uploads, step-budget warnings and
  interruptions as `HARNESS_NOTICE`, and compaction summaries as `COMPACTION`.
- **Image attachments**: when a call entry carries an `image` payload
  (`inspect_image`), `run_turn` appends one `role: "user"` message per
  payload after the whole tool group (tool answers must stay contiguous
  for strict providers): a `HARNESS_NOTICE` text part naming the path
  plus an `image_url` part with the data URL. The message records
  `image_tokens` and `image_path` for the budget estimator and the
  compaction transcript. Attached images stay in history until
  compaction; re-inspecting a path attaches a fresh copy, which is
  correct when the file changed and cheap when it did not.
- **Two-stage context management** (`context.py`): once the history reaches
  `elide_interval_messages`, and additionally whenever estimated tokens
  exceed `context_budget_tokens`, old tool outputs (those with `saved_to`)
  outside the recent window are elided to pointers; lossless, since the
  model can re-read them in the pod. The budget a session starts with
  comes from `context_budget_tokens` (or 250000); on OpenRouter and Go
  a background fetch of the models list (one daemon thread per process,
  started at session creation) overrides it with 75% of the model's real
  context window once it lands, regardless of the config value;
  other endpoints and failed fetches keep the start value. The same
  fetch captures each model's image-input support —
  `architecture.input_modalities` on OpenRouter, `modalities.input`
  (image/* entries) in Go's models.dev-shaped list, read from raw JSON
  because the typed SDK drops Go's extra fields — which
  `model_accepts_images` reads for `inspect_image`'s pre-flight
  check (only a proven text-only model blocks an attachment).
  Archived large user messages are
  elided the same way (head excerpt plus pointer to the verbatim file),
  and so are old image attachments when `elide_images` is on: the
  list-content message becomes a harness notice pointing at the pod file
  and the budget stops counting the image's tokens.
  To keep the provider prompt cache warm,
  the rewrite is batched: outside the budget-exceeded path it only runs every
  `elide_every_requests` requests, so history stays append-only (and the
  cache prefix intact) between passes. An elided output keeps its first
  and last `elide_keep_chars` characters around the pointer, so the model
  recalls the shape of the result without re-reading the file. A rewrite
  only happens when it removes at least `elide_min_savings_tokens` tokens,
  and when the tokens after the message are large the required saving
  grows with them (suffix divided by the elision-cadence horizon,
  `context._rewrite_threshold`): the excerpt is nearly as long as the
  text for small outputs, while rewriting the message re-bills the whole
  cache suffix after it at the uncached rate once per cadence window, so
  a marginal rewrite is a net loss; the budget-exceeded path ignores the
  threshold entirely but keeps the excerpt. The
  recent window is the configured `elide_keep_recent_messages` count
  capped at `elide_keep_recent_tokens` tokens, so a fresh
  ten-thousand-token output cannot make the immune window grow without
  limit (the newest message always stays).
  The token total driving these decisions is the character-count
  estimate scaled by a self-correction factor: every main-loop request
  is paired with the raw estimate taken right before it was sent, and
  the observed ratio between the real `prompt_tokens` and that estimate
  (clamped to sane bounds, reset on compaction and rewind) becomes the
  next trigger's multiplier - code- and JSON-dense histories run denser
  than 4 chars per token, and without this the trigger fires late.
  Summarization runs only if the budget is still exceeded after elision,
  keeping the system prompt, first real user message, the compaction
  summary, and the tail atomic message slice. A provider rejection
  naming the context length ("maximum context length", "prompt is too
  long", ...) is a backstop trigger of its own: the turn compacts once
  and retries the request, so a configured budget larger than the
  model's real window (custom endpoints, a failed models-list fetch)
  recovers instead of failing every request. The cadence rationale lives in
  [Prompt caching and prefix stability](#prompt-caching-and-prefix-stability).
- **Step budget**: each turn allows `max_steps_per_turn` model requests; when
  `step_warning_remaining` steps are left, the model receives a wrap-up
  notice. Past the cap the turn ends with one final model request with
  `tool_choice="none"`, delivering the status report as natural language; an
  empty report ends the turn with the plain exhaustion error. Both notices
  carry a per-turn share_file ledger: the paths actually shared this turn
  (`format_shared_files_ledger`, fed by the session's `_on_tool_event`
  through `shared_file_metadata`), plus, at exhaustion, the instruction to
  only claim a file is shared if it appears in the list, and to only
  report checks and verifications actually run. The ledger exists
  because the `tool_choice="none"` final request makes claiming "shared"
  possible while making the action impossible: in a live run the exhausted
  turn reported its chart as shared although `share_file` had never run.
- **Loop detection**: identical non-`think` calls repeated
  `REPEATED_CALL_LIMIT` (3) times within one turn trigger a one-time
  "change approach" harness notice; the same guard covers identical think
  notes (lone or batched). File-viewing tools (`read_file`,
  `inspect_image`) add the viewed file's content digest to the repeat key,
  so inspecting a regenerated file is not treated as a repeated call.
- **Session cache accounting**: every response's (prompt, cached, cost)
  triple accumulates through `ask_question`'s `usage_callback` (cost is
  `None` when the endpoint does not report one — OpenRouter and Vercel
  AI Gateway report `usage.cost` per response, Go reports 0 for usage
  within its allowance, other endpoints leave it unset); on `close()`
  the session logs one aggregate line (requests, prompt tokens, cached
  tokens, hit ratio, cost) as the health check for prompt-cache behavior.
  Main turn-loop requests additionally emit a `usage` event carrying the
  last request's `context_tokens` (the conversation's context size), the
  model's resolved `context_window` (the models list on OpenRouter, Go,
  and Vercel AI Gateway; `None` while it is unknown),
  the session's cumulative cost, plus an endpoint allowance when present:
  Go's binding meter (`{meter, percent, resets_at}` from
  `load_go_allowance`, since within the allowance the reported cost is
  always 0) or Vercel Token Pass's remaining credit and optional 5-hour
  window usage (`{label, remaining, resets_at, window_percent,
  window_resets_at}` from a cached `GET /v1/credits` read,
  `load_vercel_token_pass_allowance`); a transient credits fetch keeps
  the last successful reading, while an explicit null `token_pass`
  clears it. The typed SDK drops Vercel's `provider_metadata` extension,
  so per-request `finalProvider` is not logged; Token Pass usage is
  confirmed through the remaining-credit chip and the Vercel dashboard.
  The compaction summarizer's and subagents' requests accumulate
  silently, so the front-end chip never flashes a non-conversational
  number.
- **Subagent cost bubbling**: a subagent session is constructed with a
  `cost_sink` — the spawner's `report_background_cost` — and forwards
  every recorded request's cost to it as the request returns, so the
  main session's totals and front-ends carry the whole agent tree's
  economic cost without waiting for termination (kills, runtime caps,
  and errors are covered by construction: spend is forwarded when it is
  incurred, never aggregated at death; requests the endpoint bills at
  zero — Go within its allowance — do not forward, since there is
  nothing a front-end could render). The chain is built from a
  `cost_sink` thread-local (`state.py`), set per turn by `run_turn` and
  propagated to tool worker threads by `parse.py` alongside the other
  dispatch context: a main session's sink is its own reporter, a
  subagent's is the sink its spawn captured, so a nested spawn forwards
  through the intermediate agent and lands in the main session's
  totals. A forwarded cost updates the parent's totals and emits a
  `usage` event that re-sends the parent's last `context_tokens` /
  `context_window` (the front-ends rebuild the whole chip from one
  event, so a cost-only update must carry the gauge's numbers); before
  the first main-loop request there is nothing to re-send, so only the
  totals update and the next main-loop event carries the total. The
  token gauge itself never includes subagent prompts: `context_tokens`
  stays the main conversation's context size.
- **Lone-think acceptance**: a reply containing only `think` calls is
  accepted rather than bounced; the reply persists in history, pending
  corrective notices from earlier malformed attempts are purged, the no-tool
  streak resets, and the loop re-asks.
- Dispatched execution errors persist permanently in history (valuable
  debugging information).
- Neutral abort wording: after 3 consecutive failures, the task is ended with
  neutral language (the word "terminated" is completely removed).
- Compacts history when the context budget is still exceeded after
  output elision, retaining the system prompt, first
  real user message, the compaction summary, and the trailing atomic tool
  group. The summarizer request runs at reasoning effort "low" (it
  writes one summary, not a chain of tool calls; endpoints without an
  effort field keep it unset) and with twice the normal read timeout,
  because its transcript is the largest request in the session and its
  failure ("continuing with full history") leaves the session over
  budget. The first real user message is also included in the summarizer's
  transcript as a labeled `[pinned user request]` block, so the summary
  reflects the user's actual request; the summary notice states which parts
  were kept verbatim. `compact_now()` is the manual trigger behind the
  `/compact` command: it ignores `enable_compaction` (that switch governs
  the automatic triggers) and the budget/count gates, elides old outputs
  first — lossless — then summarizes whatever is still compactable, or
  reports "Nothing to compact yet." when there is nothing.
- Emits JSON events (`status`, `tool_call`, `model_message`, `compaction`,
  `usage`, `error`) with quiet corrective statuses and full `raw`/`arguments`
  details.
  When a tool's raw return value is a dict it also travels as
  `structured_output` on the finished event, so consumers (the web server,
  the Worlds benchmark harvest) get the structured share_file metadata the
  stringified `output` display field cannot carry.
  A `skipped` parser event renders like a finished tool row.
- User interruption raises `TurnCancelled` inside the `started` event hook. The
  cancelled turn ends immediately: no further model request happens within it.
  The notice it records names what cancelled the turn (CANCEL_NOTICES, chosen
  by the `reason` argument of `session.cancel`): a user interrupt says "wrap
  up and report what you have", a runtime cap, a model or user kill, and a
  teardown each get their own honest line — the same "user interrupted" text
  once landed in killed subagents' transcripts, where there is no user, and
  it misled a log investigation. The notice sits in history as the turn's
  last message: the model reads it later, as context of the next turn, not
  as an immediate instruction.
- **Rewind points**: `run_turn(query, rewind=None)` records an optional
  rewind point for the web UI's undo feature: a dict with the message
  key, the pod-side workspace snapshot taken before the turn (outer
  tree plus nested repository trees), and the pod's identity. The point
  lives beside the message (keyed by id, never inside the content the
  model sees), survives elision rewrites (matched by identity), and
  survives compaction marked as compacted: the UI still shows the
  message, and rewinding to a compacted point cuts the history back to
  its verbatim beginning (system prompt plus first real user message —
  the summary covering the point cannot be split) while the point's
  tree snapshot still restores exactly. `rewind(key)` truncates history
  to just before the point — deleting the message and everything after,
  clearing the pending failures and pending injections, and returning
  the original text for the input refill. `record_rewind_notice`
  appends a harness notice telling the model what the rewind left
  behind (with a revert: history and workspace agree; without one: the
  workspace may contain files from the undone work). File rollback is
  the caller's responsibility and must precede it. CLI and subagent
  turns pass no rewind and pay nothing.
- **Queued-message injection (fast queue)**: `queue_injection(item)` holds
  a fast-queued web message thread-safely; `withdraw_injection(item_id)`
  removes one before delivery so the UI can revert it to slow queueing or
  cancel it. At the top of the turn loop, after the previous tool batch's
  results are in history and before the next `ask_question`:
  `apply_injections()` appends every pending message to `self.messages`
  (through `_prepare_user_message`, so large injected messages archive
  like turn-starting ones) and emits a `user_message` event carrying the
  message's client id. An optional `injection_filter` (subagent sessions
  get one) drops items it rejects at this last moment: an injected
  completion notice may have lost the race to the session's own wait_for
  while it sat queued. The batch is never broken and the turn never
  interrupted: the model simply cannot make another request without the
  message being in the same one. Injections left pending when a turn ends
  (final response, error, cancellation) are returned to the web session's
  inbox by the worker, which emits a slow-state event so the pill stops
  saying SENDING... and they run as the next turn instead of being
  dropped. A rewind request is an inbox item like a message, so it too
  runs strictly between turns.
- **User message archives**: before appending the user message, `run_turn`
  hands it to `_prepare_user_message`: messages at least
  `user_message_archive_min_chars` long are archived verbatim into the pod
  by `user_messages.py` and annotated with the archive path (a failed
  archive logs and leaves the message unannotated). `_reviewer_log`
  provides the `review_work` reviewer its conversation snapshot: the
  pending review call is filtered out of the trailing assistant message
  (its sibling calls in the same batch stay; the message disappears only
  when the review call was its sole content), and the provider is
  installed as a thread-local around
  `parse_and_execute_tools` and popped on every exit path.

### `src/syna/ask_utils.py`

Shared helpers: `show_welcome()` banner and `ask_question(client, model,
messages, delay, effort, dump_path, response_format, accept_reply,
session_id, tools, tool_choice, usage_callback, timeout_ms)`: sends model requests with configurable delay,
request dumps, and native `tools` and `tool_choice` parameters. Every request
carries `max_tokens` from the `max_output_tokens` config value (default
16384), so reasoning models cannot starve the visible reply of the
provider's default completion budget; `finish_reason` and the
prompt/completion/reasoning/cached token split are logged for every
response. A reply that hit the output cap (`finish_reason` "length" or
"max_tokens", or completion tokens at `max_tokens`: providers neither
agree on the reason nor reliably report one for truncated tool-call
batches) is marked with an internal
`_capped` flag so the session can warn the model explicitly; the
request-message allowlist keeps the flag off the wire.
Network-class transport failures on the request itself (`httpx.TransportError`:
a provider stall, a dropped connection; the requests are not streamed,
so a response that needs longer than the read timeout looks identical
to a dead connection) are retried twice with 5 s and 15 s pauses, and
other failures propagate unchanged; on OpenRouter, rate limiting and
server errors answer with status codes the SDK's own retry already
handles. The optional `timeout_ms` override replaces the client's
configured read timeout for one request. A `cancel_event` ends the
retries early: a Stop pressed during a stalled request raises
`TurnCancelled` at the retry boundary instead of waiting out every
retry, and the pauses wait on the event so they end the moment the
stop lands.
When a `session_id` is given, the request-body routing fields
are chosen per endpoint family by `sticky_routing_fields` (session_id on
OpenRouter and Vercel AI Gateway, prompt_cache_key on OpenAI, nothing on
other custom endpoints), so provider-side prompt caches stay warm where
the endpoint supports it and strict endpoints never see unknown top-level
fields; on OpenCode Go the same id rides in the required
`x-opencode-session` header instead (`opencode_session_headers`). The
Go-specific translator (`friendly_go_error`) turns known Go failures
(rejected key, missing subscription, exhausted allowance) into short
actionable messages, and `friendly_vercel_gateway_error` does the same
for Vercel AI Gateway, including Token Pass-scoped key failures,
exhausted Token Pass credit, and the 5-hour window limit. Unknown errors
keep their raw text. The full strategy is
described in [Prompt caching and prefix stability](#prompt-caching-and-prefix-stability). An
optional `usage_callback` receives the (prompt_tokens, cached_tokens,
cost) triple of every response, including retried attempts, for
session-level accounting; cost is `None` when the endpoint does not
report one. Accepts an optional `accept_reply`
validator that raises `ReplyRejected` on channel impersonation in content or
tool call arguments. Transient empty responses are retried up to
`EMPTY_RESPONSE_MAX_ATTEMPTS` times. Request dumps redact image data
URLs (`protocol/images.py`) so `inspect_image` attachments do not
balloon the diagnostic files.

### `src/syna/interaction.py`

User-interaction bridge between the `ask_user` tool and the host interfaces.
Tools never touch sessions or terminals directly: before running a turn, the
interface registers a responder thread-locally (propagated into tool worker
threads by `parse.py` like the container binding). `ask()` blocks until the
responder returns the user's answer, raising `InteractionError` when no
responder exists (non-interactive runs) and `InteractionCancelled` when the
task was stopped. `PendingQuestion` is the thread-safe state for one pending
web question: the session worker opens it and blocks on the answer queue
while WebSocket-handler threads resolve or release it (a released question
unblocks with a `None` sentinel).

### `src/syna/conversation/ask.py`

CLI entry: setup checks, the welcome banner, and the prompt loop. Renders
session events (`_print_event`), showing tool calls as they start (as a
deduplicated status line), marks failed and skipped rows, and prints a
`/get-from` hint when a `share_file` result carries delivery metadata; a
finished background record prints its outcome line. Input runs through
`prompt_toolkit` (with `patch_stdout`, so worker events never clobber the
prompt line) into a `TerminalChat`; the prompt session is created lazily so
importing the module stays side-effect-free. Each conversation mints its
own `syna-cli-...` session id (the web server passes its client id), which
OpenCode Go's required session header rides on.

### `src/syna/conversation/terminal.py`

The terminal front-end, mirroring the web server's worker architecture in
miniature. `TerminalSession` owns one conversation: a worker thread dequeues
inbox items and runs one `AgentSession` turn per user message, clearing any
pending stop right before the turn starts (a stop typed between turns
survives until then), registering the `ask_user` responder per turn, and
resolving a pending question through an `interaction.PendingQuestion` the
prompt thread answers. Messages typed mid-turn queue FIFO for the next turn;
`rewind` inbox items run strictly between turns, and a rewind requested
while busy is parked in `pending_rewind` and runs right after the stop takes
effect. `TerminalChat` is the prompt loop: lifecycle commands (`/stop`,
`/newchat`, `/exit`), background-work commands (`/jobs`, `/jobs <id>`,
`/kill <id>` — the kill runs off the prompt thread), rewind commands
(`/undo`, `/rewind [n]` with a numbered mode prompt), the history command
(`/compact` — refused while busy, `session.compact_now()` otherwise),
delegation of pod
transfer commands to `commands.py`, the Ctrl+C matrix (busy → stop,
double-Ctrl+C within the force-exit window → hard exit of a wedged
session, question → release, idle → exit), and EOF semantics (a running
task finishes before exit). Every command handler runs under a guard, so
a failing pod call reports an error instead of killing the loop. Worker
output flows through an injected printer,
keeping the state machine testable without a console. `ask.py` renders
`usage` events into a sticky bottom toolbar on the prompt session (just
above the input line: `7k/1M ctx · $0.0003`, `7k ctx` while the models
fetch is unknown, and on Go the allowance meter replaces the dollar
segment like the web chip) that every event redraws in place through
`UsageBarState` and a thread-safe `Application.invalidate` — a turn's
requests and subagent cost forwards update one line instead of
scrolling per-request usage lines through the transcript, giving the
terminal the same per-response context and session-cost feedback the
web UI's top-bar chip shows.

### `src/syna/conversation/commands.py`

User slash commands (`/send-to`, `/get-from`, `/help`, `/exit`) executed locally on
the host. `send`/`receive` copy files between host and pod through the
session's container; they open native file dialogs via tkinter, so the CLI's
file-transfer commands require a desktop session. `parse_and_execute_command`
validates and dispatches; the terminal front-end delegates these to the
registry after its own terminal-level commands.

### `src/syna/__init__.py`

CLI entry point. `main()` clears any inherited Windows ignore-Ctrl+C console
attribute, starts the ask loop, handles Ctrl+C, and closes the global Docker
client on exit.

### `src/syna/windows_console.py`

Native Windows console control-event bridge for Ctrl+C and Ctrl+Break.
`clear_inherited_ctrl_c_ignore` calls `SetConsoleCtrlHandler(NULL, FALSE)` to
undo the console attribute a background launcher can pass down (that flag
makes Windows discard Ctrl+C before Python's signal machinery sees it, with
no `^C` echo). `WindowsConsoleControlBridge` installs a `ctypes` console
control handler before uvicorn starts; the handler runs on the console
control thread and routes `CTRL_C_EVENT` and `CTRL_BREAK_EVENT` directly to
`_ShutdownAwareServer.handle_exit`, so shutdown does not depend on pending
signals being checked on the Python main thread. Off Windows the module is
inert.

## 7. Capabilities

The tool families the model can invoke, one section per family. The
registry, the pod-artifact conventions, and the `execute_command`
hardening live in `tools.py`. The browser stack has its own chapter
([The browser stack](#8-the-browser-stack)); speech is covered in
[Voice and narration](#11-voice-and-narration).

### `src/syna/capabilities/tools.py`

The tools exposed to the model: `think` (no-op reasoning record; produces a
`(noted)` tool result — or, when the thought text embeds a tool call in
angle-bracket tag form (a real failure mode observed live: the model
wrote its next call as text inside the think arguments and the embedded
call never ran, which the agent misread as silent harness failures), a
corrective result naming the embedded tool and stating that embedded
tool calls are never executed and must be re-issued as real calls; the
marker is matched through a regex assembled from `chr(60)` so this
source file never carries the raw sequence itself),
`execute_command` (shell or argv style inside the container),
`read_file`, `edit_file` (both proxied into the pod through temp copies),
`web_search`, `browser`, `inspect_image` (attaches a pod image to the
conversation so the model sees it directly; see `vision.py`),
`speech_to_text` (pod audio →
transcript, saved to /workspace/transcripts with a preview in the result;
optional ISO-639-1 `language` hint, auto-detect when omitted),
`text_to_speech` (pod text → speech audio in /workspace/audio),
`text_to_image` (prompt → generated image in /workspace/images via
`image_generation.py`; both speech tools reuse `speech.py`),
`share_file` (registers a pod
path for user download; a missing path is reported as a normal error row
with exit code 1, and the delivery metadata reaches the client through the
`structured_output` event field), `ask_user` (asks the user a question
with optional choices and blocks until they answer; validates its arguments,
returns a clean error dict in non-interactive contexts, and propagates
`InteractionCancelled` when the task is stopped mid-question; the client
adds the "Other: Type your own response" option itself, and an empty
choices array means an open text answer), and `review_work` (isolated
adversarial verification through `verification.py`; the reviewer's report
is the tool result). The final answer to the user is
delivered as natural language text when the model completes its work without
tool calls.

Pod artifacts are written read-only as an integrity barrier (the model has
root and can undo it; the point is that a result already reported cannot be
silently overwritten; regeneration produces new, timestamped names):
`_write_into_pod` chmods 444 every artifact it copies in (screenshots,
transcripts, audio, generated images), `execute_command`'s pod-side runner
chmods its `/tool_outputs/` capture file, and `_persist_tool_output` in
`parse.py` chmods the host-persisted outputs. Host-side logs and session
dumps are deliberately not read-only: their writers rewrite them in place
(os.replace over a read-only target fails on Windows).

Blocking-operation boundedness (audited when the harness moved to
terminal, cancel-based timeouts; updated when the browser tool got the
same treatment): every network and model request carries an explicit
timeout; the speech and image-generation endpoints use
`httpx.post(timeout=timeout_ms)` and the vision and reviewer requests go
through the model client's configured timeout and retry policy, so those
calls honor the harness deadline or finish just past it, within the stop
grace. The browser's Playwright operations each carry their own timeouts
(navigation 30 s, clicks 4-7 s, selects 3 s, reload 20 s), and their
aggregate is now bounded too: each browser tool command runs under
`browser_command_timeout_s`, raced against the harness cancel event, so
a wedged command is cancelled mid-flight and reported as a timeout
instead of leaning on the harness deadline. The bollard `exec` and
`copy_to`/`copy_from` calls behind `execute_command`, the file tools, and
`share_file` carry no client-side timeout parameter; `execute_command`
bounds itself with the pod-side `timeout -k` kill, and the rest are
bounded by the harness deadline: a wedged engine surfaces as a hung-call
notice after the stop grace instead of blocking the session forever.

Every docstring becomes the model-facing tool documentation through the
request's tool schemas (`get_tool_definitions` in `tool_schemas.py`
splits it into the tool description and per-argument descriptions), so
the docstrings must stay in sync with actual behavior.

`execute_command` hardening (reliability inside the pod, not restriction:
the model keeps full root and can cd, edit system files, and install
packages): the command runs via `timeout -k 5 <command_timeout_s> bash -c`
inside the pod so hangs are killed inside the pod, before the harness
deadline; its output is
redirected to `/tool_outputs/NNNN_execute_command.txt` (file capture means
background processes started by the command cannot hold the exec stream open
and hang the harness); a per-command environment adds non-interactive
conveniences (`DEBIAN_FRONTEND=noninteractive`, pagers to `cat`,
`GIT_TERMINAL_PROMPT=0`, ...) that the model can override inline. A second
exec reads a bounded view of the output file (byte head-and-tail at
`max_command_output_chars`) together with the recorded exit code; a
missing or non-numeric exit file reports "exit code not recorded"
instead of asserting a code, and the result tag carries no `exit_code`.
Exit codes 124/137 (timeout killed) map to status `timeout`, other non-zero
codes to status `error`. A timeout-killed call additionally carries an
explicit `TIMEOUT:` notice on the result text stating exactly what happened
(killed at the limit, with the exit code; 137 hedged between the timeout's
final kill and a system kill such as out-of-memory), naming the effective
maximum runtime of one execute_command call (`command_runtime_limit_s()`),
and pointing at background jobs (`nohup ... &`) for longer work. When no call
output path is set (direct host-side
use), it falls back to a plain `container.exec`.

### `src/syna/capabilities/editor.py`

Line-based reading and editing for the `read_file` and `edit_file` tools,
designed to round-trip files byte-exactly. Reads decode with
`surrogateescape`, so bytes that are not valid UTF-8 survive an
unrelated edit untouched (the numbered display maps them to U+FFFD;
`errors="replace"` would have corrupted them permanently on write).
Content splits on `\n` only, matching `grep -n` line numbering, where
`splitlines()` also broke on form feeds and U+2028 and sent edits to
the wrong line. Each line's own ending is remembered (a per-line `\r`
flag), so a uniform file keeps its style on write and a file with
mixed endings keeps every unchanged line's original ending while lines
produced by an edit inherit the ending of the line they replace or
follow (a `replace_string` span adopts its first line's ending).
Edit operations are
flat objects with an `operation` discriminator and the payload fields at
the top level: `create` (`text`), `insert_above` (`line`, `text`),
`replace` (`line`, `text`), `delete` (`line`), and `replace_string`
(`old_string`, `new_string`). `line` is a 1-based integer or inclusive
`[start, end]` range (single line only for `insert_above`), and `text`
is one string whose embedded newlines become lines; one trailing newline
is ignored for `insert_above` and `replace`, while `create` writes the
text verbatim and adds a missing trailing newline. `tool_schemas.py`
takes an explicit inline `oneOf` schema override from `ARGUMENT_SCHEMA_OVERRIDES`
in `editor.py`, so the model sees every operation's exact keys and the
schema stays next to `OPERATION_FIELDS`. Validation never coerces or
auto-fixes a call: it collects every detected problem before touching
the file and raises one `ValueError` headed "no changes were written",
with a path (`operations[i].field`) and a tailored message for each
mistake. The messages distinguish non-array operations (with a
one-element array example), empty arrays, non-object elements, missing or
unknown `operation`, legacy nested `name`/`args` and single-key shapes,
legacy field names (`lines`, `line_num`, and similar) with their
replacements, stray keys with their owning operation, missing keys,
wrong field types (including a list passed as `text`), ranges passed to
`insert_above`, reversed or out-of-bounds lines with the file's line
count, overlapping ranges with the conflicting lines, `create` combined
with other operations or targeting an existing path, and
`replace_string` matches that are absent or ambiguous (absent matches
point at the line-number prefix trap; ambiguous ones report the matching
line numbers). `replace_string` swaps the one exact
occurrence of a text snippet and runs after the batch's line operations.
The `create` operation must be the only operation in the batch and
requires a path that does not exist yet, in either execution mode. A
successful edit returns a unified diff of the applied change, bounded to
a head-and-tail view at `DIFF_MAX_CHARS` (2000), empty when the file is
unchanged, so the model can confirm an edit landed without spending a
follow-up `read_file` (a live session showed exactly that wasteful
re-read pattern). All line operations in one call are collected against
the file the call started with and applied together, so combined
operations use one numbering and never need mid-call recalculation.
Reads
default to the first 1000 lines (`start` and `limit` narrow them) and
open with a `[N lines]` header stating the file's total, so the model
sizes a follow-up window without re-reading or counting.

### `src/syna/capabilities/imaging.py`

Image processing shared by the vision pipeline and the web server's inline
image endpoint. `fit_image_to_box` writes a PNG copy of a source image
downscaled into a 1024x1024 box (CMYK converted to RGB first);
`image_exceeds_box` tests an open Pillow image against the box;
`MAX_SERVE_BYTES` (50 MB) and `RECOMPRESS_BYTES` (5 MB) bound what the
image endpoint will serve.

### `src/syna/capabilities/vision.py`

`inspect_image(file_path)`: attaches an image to the current session's
history so the model looks at it itself in its next reply (there is no
separate vision request). Copies the image from the pod, converts it to
PNG downscaled into a 1024x1024 box (via `imaging.py`), base64-encodes
it, and returns a `note` for the tool result plus an `image` payload
(path, dimensions, data URL, estimated token cost); `parse.py` extracts
the payload and `session.py` appends it as a user message after the
tool group. Before touching the pod, `model_accepts_images` (session.py)
blocks the call with an `{'error': ...}` dict when the fetched models
list proves the model is text-only; unknown support (fetch pending,
failed, or on an endpoint with no models list) proceeds optimistically.

### `src/syna/capabilities/image_generation.py`

Text-to-image generation through OpenRouter's dedicated Image API
(`POST /api/v1/images`). `ImageSettings` (frozen dataclass) carries the
model from `.env` (`IMAGE_MODEL`); when unset the caller reports the feature
as not configured by the user. `generate_image(prompt, settings)` posts the
prompt, decodes `data[0].b64_json`, and returns a `GeneratedImage` (bytes
plus media type; `image/png` when the provider omits it, `extension` maps
the media type to a file extension). The API bills all-or-nothing, so
failures (non-200, malformed response) raise `ImageGenerationError` with a
user-safe message carrying the provider detail.

### `src/syna/capabilities/verification.py`

The `review_work` reviewer session. `run_verification(summary)` runs an
isolated single-turn request: fresh client (`create_model_client`),
`assets/verifier_prompt.md` as the system prompt, **no tools**; whose
user message carries the last `verify_log_tail_chars` characters of the
agent's serialized message history (`json.dumps` with image data redacted,
minus the assistant message holding the pending `review_work` call itself) inside a
` ```text ` block labelled "Last N chars of agent execution log",
followed by the summary the agent intends to report. The reviewer model
is `VERIFIER_MODEL` (falling back to `MODEL`) at `VERIFIER_MODEL_EFFORT`
(default `high`); the reviewer's text is the tool result and nothing
else: no diagnostic dump, no UI/history artifacts beyond
the tool call and its result. Each review is its own conversation and
carries a generated `syna-reviewer-...` session id, which OpenCode Go's
required session header needs. The request runs with twice the normal
read timeout (it is the session's largest single request) and rides the
running turn's cancellation event, propagated next to the conversation
provider: a Stop pressed during the review aborts the request at the
transport-retry boundary and the tool reports the cancellation instead
of a failure. The reviewer's cost folds into the calling session's
totals through the dispatch context's cost sink (`get_cost_sink`), so
a review's price shows on the session's front-ends like subagent spend
does. The conversation snapshot arrives through
a thread-local provider (`set_conversation_log_provider` /
`current_conversation_log_provider`), propagated into tool worker
threads by `parse.py` like the container binding; failures follow the
`inspect_image` convention: an `{'error': ...}` dict, never a raise.

### `src/syna/capabilities/processes.py`

Detached background processes in the pod, behind the `process` tool
(actions `spawn`, `check`, `kill`). Also the home of the per-session
background registry shared with `subagents.py` (which imports it; this
module never imports session machinery, so there is no cycle).

- **Registry.** `PodRegistry` holds process and subagent records behind
  one lock, the id-reservation set shared by both kinds, and two
  optional hooks the server registers: `event_sink` (subagent UI
  streaming) and `completion_sink` (wake notices). `registry_for(container)`
  keys by container identity, so the session worker, subagent runners,
  and server request threads all resolve the same registry;
  `drop_registry` runs at session teardown. Registries are in memory:
  a server restart loses them (the processes keep running under their
  `timeout` wrapper; `ps` in the pod is the recovery path). All pod
  calls in the whole codebase go through the shared helpers in `pod_io`
  (`pod_exec`, `pod_copy_to`, `pod_copy_from`, `pod_call`): bollard's
  client multiplexes every container call over one persistent HTTP
  connection, and concurrent calls from the watcher, tool workers, and
  server threads corrupt it (observed live as `CannotSendRequest`,
  which once killed a watcher mid-session).
- **Ids.** A `name` argument becomes the id verbatim
  (letters, digits, underscores, and hyphens, with single dots between
  segments; no leading, trailing, or doubled dots, so a name can never
  escape or alias the artifact directory layout); auto ids count per
  kind (`process_0001`). Ids are unique across both registries and never
  released, so `wait_for` ids are unambiguous and output directories
  cannot be aliased. Rejections follow the what/why/how style. All
  model-facing text (tool arguments, docstrings, error strings, notices)
  calls the id the "process name" or "subagent name" — a user-chosen
  `name` becomes the id verbatim, so the two always coincide; the word
  "id" only appears in internal code, logs, and this document.
- **spawn.** One exec starts `setsid bash -c <launcher>`: the launcher
  is a session leader detached from the exec call, backgrounds
  `timeout -k 10 {cap}` (no `setsid` around it, so
  `$!` and `wait` still target timeout itself), records timeout's pid
  into the process's `pgid` file, and records timeout's exit status as
  the process's `exit_code`. Verified live: GNU timeout makes itself
  the process group leader (`setpgid(0,0)`) with the command and its
  children in that group, so timeout's pid is the group id and
  `kill -- -PGID` reaches the whole tree, timeout included. The
  command runs as `exec stdbuf -oL -eL bash -c <command>` (line
  buffering: redirected output is block-buffered otherwise) with
  output going to `/workspace/processes/{id}/stdout` and `stderr`.
  Spawn polls briefly for the `pgid` file and fails cleanly when it
  never appears. The launcher also stamps `started_at` (pod clock,
  right before `timeout` begins) alongside `pgid`, and stamps
  `finished_at` when `timeout` returns; both stamps are pod-clock
  epoch seconds with sub-second precision where `date` supports `%N`,
  so ended runtimes (`finished_at - started_at`) are immune to
  host/pod clock skew and to the spawn dispatch latency baked into
  the host-side `started` field. A stamp a pod's `date` cannot write
  with sub-second precision parses as None and reports fall back to
  the host clock. Exit code 124 means the runtime cap fired; a manual
  kill of the group reports 128+signal through the same file. No
  host-side reaper: processes die with the pod. A spawn's
  `max_runtime_s` argument overrides the configured cap for that one
  process; the chosen cap is stored on the record, so every report
  (check, wait_for, completion notice) quotes the cap that actually
  wraps the command.
- **check/kill.** `check_process_state` probes state and tails
  (bytes-capped pod-side, base64-framed so the output cannot fool the
  marker parse, truncated to `check_tail_chars` host-side).
  `kill_process` signals the recorded process group (`TERM`, then a
  pod-side SIGKILL follow-up), never touching artifacts; the kill then
  blocks — bounded, because the SIGKILL follow-up guarantees the end —
  until the exit lands, so the response always carries the final exit
  code and no "lands later" promise exists. Only a response that
  really delivered the outcome suppresses the completion notice: a
  model kill marks the record collected (the response was the
  delivery), a user kill leaves the flags so the notice still tells
  the model the work was stopped, and the pathological timeout path (a
  process surviving SIGKILL) promises the notice instead. This is the
  process-side twin of the subagent kill flow, kept consistent: the
  subagent's stop lands at its next pause (potentially minutes away),
  so its kill stays async and its notice is the delivery; the
  process's stop is immediate and its response is the delivery.
- **Pre-rollback sweep.** `stop_running_background_work(container,
  on_stopped, settle_timeout_s)` stops every running process and
  subagent before a workspace rollback (used by the web server's
  rewind and shared with the CLI's). Each record is marked
  `outcome_collected` before the kill, so the exactly-once machinery
  suppresses the model-facing completion notice entirely — the honest
  state for a rewound timeline that never knew about the work. The
  sweep repeats until no work is running or the settle budget
  (`SUBAGENT_SETTLE_S`) expires, catching a dying subagent's
  last-gasp spawn, and fails open; `on_stopped(kind, record, summary)`
  reports each successfully stopped record.
- **Completion watcher.** One thread per registry, started lazily on
  the first spawn and living for the registry's lifetime (a cheap
  3s poll loop; it only execs while processes exist, and exits when
  the registry is dropped), reads the pod for
  `exit_code` markers (the launcher's `finished_at` epoch stamp rides
  along in the same exec) and fires the single
  completion notice per process through `fire_completion`: a payload
  with the id, the record's parent id, a one-line UI summary, and the
  model-facing notice. The server pushes the summary as a
  `background_done` event and routes the notice by parentage: a
  top-level spawn's notice is enqueued into the worker's inbox, which
  wakes an idle worker or queues behind an active turn; a record
  spawned by a subagent is injected into that subagent's live turn
  instead (see the server section) — a notice never crosses the
  parent/child boundary upward. In both routes the notice is dropped
  when the model already collected the outcome: `wait_for`, `check`,
  and `kill` all set the
  record's `outcome_collected` flag when their report carries the
  final outcome, finalize skips the notice for it, the server skips
  delivery, a top-level notice already queued by then is dropped at
  dequeue time (`_notice_is_stale`), and an injected one is dropped at
  apply time by the subagent session's `injection_filter`, so work
  that ends on its own reaches the model exactly once. A check of a
  *running* process sets
  nothing: a check racing the real end may legitimately produce two
  messages (one report, one notice). Queued top-level notices also
  drain as one
  batched wake message instead of one turn each (the server's
  `_merge_notice_batch`), and reports quote the runtime measured at
  the record's end time (`finished_at`), not at report time — the end
  time is the launcher's own pod-side stamp, adopted by finalize and
  every report path, so a watcher poll delayed by a long-running
  `execute_command` on the same pod still reports the true runtime.
  When the launcher's `started_at` stamp is also present, the runtime
  is `finished_at - started_at`, both pod-clock, rather than a
  pod-to-host clock mix (a 5s cap was once reported as "after 4s"
  that way). Reports for still-running work keep the host clock,
  which is self-consistent.
  All pod calls serialize over bollard's single HTTP connection, so a
  notice can still lag behind a long-running `execute_command`; a late
  notice is a correct one. A failed probe is retried: only consecutive
  failures declare the pod gone, so one transient error under load
  cannot silence notices for the rest of the session (observed live
  before the retry existed).
  `wait_for` waits on the record's real state, not on "settled": for
  a subagent whose stop was already requested it keeps waiting until
  the record leaves `running` (the stop lands at the subagent's next
  pause), because a requested stop is not an outcome — the old
  behavior returned the mid-state check output instantly and pushed
  the model into a blocking `execute_command sleep` workaround
  (observed live). At the deadline on such a record the tool reports
  "still stopping" and repeats that a notice arrives when it has
  fully stopped. A wait whose first probe already reads ended says
  precisely when the work finished — "already finished when this
  wait started", or "finished Ns after your previous wait ended"
  (each record remembers `last_wait_ended_at` from the wait that
  timed out) — instead of the misleading "finished during this wait"
  the old text used for both cases.
- **Exactly-once delivery map.** An outcome reaches the model through
  one of two channels: a report (wait_for, check, kill's own
  response) inside a tool batch, or a completion notice between
  batches. Deduplication happens at the delivery hops, which are
  always strictly after any racing report: the firing-time check in
  `_on_background_completion` (a collected outcome is never routed at
  all), the dequeue-time `_notice_is_stale` for top-level notices
  (they queue behind an active turn and are re-checked when the turn
  ends), and the apply-time `injection_filter` for notices injected
  into a live parent subagent. Notices only ever surface between tool
  batches, while reports complete inside one, so no interleaving
  delivers an outcome twice; a fired-then-dropped notice is a queued
  payload and a log line, by design. The single source of truth is the
  record's `outcome_collected` flag, set only by report paths that
  actually returned a terminal outcome. Verified by a delivery audit
  (2026-11-09) that traced every hop and interleaving; the audit also
  fixed the process-kill asymmetry (a model kill used to suppress the
  notice unconditionally while its response did not always contain
  the final exit code).

### `src/syna/capabilities/subagents.py`

Background subagents: full `AgentSession` instances on their own
threads, behind the `subagent` tool (same action shape). Same
system prompt, model configuration, and shared pod; `AgentSession` is
imported lazily inside the runner (importing it at module level would
close a cycle: tools -> here -> session -> parse -> tools).

- **spawn.** Gating before anything expensive: depth first (the
  spawning context's nesting level comes from a thread-local set by
  the runner and propagated by `parse.py` onto tool worker threads;
  a spawn is allowed while child level <= `max_subagent_depth`), then
  the `max_concurrent_subagents` cap, then id reservation. The same
  thread-local pairing records the spawning subagent's own record, so
  every record the turn spawns is stamped with `parent_id` — the
  completion notice's routing key. The first
  user message is a nesting header ("nesting level N of M; you cannot
  ask the user questions") followed by the goal. Tools a background
  worker cannot use are removed from its schemas
  (`AgentSession(excluded_tools=...)` seam): `ask_user`,
  `text_to_speech`, `text_to_image`, `review_work` (its work is judged
  by the spawning agent, and the verifier's conversation provider does
  not exist on its threads anyway), and `share_file` (what reaches the
  user is the spawning agent's call, based on the subagent's report).
- **Runtime cap.** A `threading.Timer` at the record's runtime cap
  (the spawn's `max_runtime_s`, else `subagent_max_runtime_s`) calls
  `session.cancel()`; the turn unwinds at the next pause and is
  recorded as "stopped by the runtime cap", and the same cap value is
  quoted by every report. Allegro inheritance: a
  subagent spawned from an Allegro turn gets `set_allegro(True)` (the
  lighter runtime profile), so delegated speed
  matches the spawning turn's.
- **message.** `message_subagent` sends the parent's text into a
  running subagent: the text is queued raw (no framing added) through
  `session.queue_injection` and lands in the subagent's history at the
  next request boundary via `apply_injections`, so it never interrupts
  a running tool call. The subagent viewer renders it as a notice row,
  and the next request's dump carries it into the transcript. Gating
  runs under the registry lock, and every runner state flip (normal
  end, kill before start, runner failure) holds that same lock, so the
  ended-record check cannot race. One residual window: a message
  queued while the turn's final model request is in flight may go
  unread; the runner drains and logs such leftovers at finalize.
  Refusals cover the unknown id, an ended record, a stop already
  requested, and a session that has not started yet.
- **Streaming.** Session events are compacted (`model` text,
  `tool` rows with signature and capped previews, `error`s,
  `share_file` metadata, and a final `done` row), appended to the
  record's capped in-memory history under a lock, and delivered
  through the registry's `event_sink`; the server pushes them as
  non-persistent `subagent_message` events (the subagent viewer
  fetches recorded history from the registry on open, so reconnect
  replays never flood the main event log). A subagent's `share_file`
  call reaches the parent session's sharing machinery, so files it
  shares are downloadable as usual.
- **Artifacts.** The real-time message dump is the session dump
  machinery itself (`session_id="subagent-{id}"` ->
  `message-session-log-subagent-{id}.json`). At check, kill, and
  natural termination the dump is copied into the pod at
  `/workspace/subagents/{id}/messages.json`, with the final response
  alongside as `response.md`; all copies are read-only and a kill
  never destroys them, so every path reported to the model is true
  when it reaches it (the copy always precedes the report; the
  check-path copy is deliberately unconditional so the model always
  reads the latest snapshot). Kill and the runner's finalize pass
  serialize on the registry lock, so a kill report cannot interleave
  with a completion. A kill is a graceful cancel (stop at the next
  pause); its report names the paths immediately, and the completion
  notice confirms the final artifacts afterwards.
- **Completions.** The runner finalizes on every end (natural, cap,
  kill, error): response fallback is the last assistant message in
  history (a cancelled turn emits no final message), then the same
  single completion notice fires as for processes. Every end fires the
  notice, including a kill by the model: the kill response promises a
  notice when the stop lands, and the landing is information the
  caller does not have — the old suppression broke that promise and
  the caller had to poll check/wait_for repeatedly to learn what the
  notice should have said (observed live). When the subagent produced
  no response, the notice says so instead of naming a response.md that
  does not exist. A kill by the user delivers "was stopped by the
  user". Routing is by parentage: the notice reaches only the
  spawner (top-level inbox, or an injection into a live parent
  subagent's turn; dropped when the parent is settled or gone).

### `src/syna/capabilities/rewind.py`

Workspace snapshots backing the web UI's rewind feature. The pod's
init (`pod_init`'s rewind step) installs git and prepares a shadow
store: a git repo at `REWIND_SNAP_DIR` (`/var/lib/syna/snap.git`) whose
work tree is `REWIND_SNAP_ROOT` (`/workspace`) — the directory every
command and tool artifact lives in (`execute_command`'s runner cds
there first); the container's nominal WORKDIR is `/` and holds the pod
machinery that must never be reverted. Every pod call here goes through
`pod_io` like the rest of the codebase. The whole feature is off unless
the `checkpoints_enabled` setting is turned on in the settings GUI.

- **Snapshot** (`snapshot(container)`): before each user message is sent,
  the session's worker snapshots `/workspace`. One exec runs
  `git status --porcelain` first: when the workspace AND every nested
  repository are unchanged, the previous snapshot mapping is reused
  (near-zero cost on idle trees — a nested repo's internal edits do not
  dirty the outer gitlink, so they are checked explicitly); otherwise
  the outer tree is written with `git add -A && git write-tree`. Each
  nested repository's tracked files are then staged through a temporary
  index (`GIT_INDEX_FILE`, so the repository's own index and HEAD are
  never touched) and recorded as `nested: {path: tree}`. The cache is
  seeded at pod creation — `create_container` snapshots the pristine
  workspace (shared copy included) right after init — so the first
  message's rewind point is the pristine tree at the cost of one status
  call, and rewinding to the first message restores the pod exactly as
  handed over. Any failure returns None — the message then simply has
  no rewind point. The last mapping per pod is cached host-side (keyed
  by container identity, forgotten at pod destruction), and a
  successful rollback re-points it so the next snapshot's skip check
  stays true.
- **Rollback** (`rollback(container, tree, nested)`): the outer restore
  is `read-tree` + `checkout-index -a -f` + `clean -fd` against the
  shadow store: every file the snapshot tracked is rewritten,
  everything that appeared after it is deleted, and `.gitignore` is
  respected so ignored files (.venv, node_modules, .env) survive and
  may linger stale. Each nested repository is then restored from its
  own snapshotted tree through a temporary index: tracked files return
  to their snapshot state, the repository's `.git` (history, HEAD,
  index) and its gitignored files are untouched, and untracked
  non-ignored files added after the snapshot are removed — the restored
  files show as a dirty working tree, the honest consequence of
  reverting changes inside a tracked project. The pod confirms with a
  marker; a False answer means the workspace is in an unknown state and
  the caller must not truncate history (files first, then messages).
- **Nested repositories and post-snapshot clones**: a rollback's outer
  clean refuses to remove directories containing a `.git`, so a repo
  cloned after the snapshot survives untouched (it is not in the
  snapshot's nested map); the shadow store's own git dir sits outside
  the work tree.
- **Scope**: exactly the `/workspace` tree. Installed packages, `/tmp`,
  `/tool_outputs`, `/user_messages`, `/home/user/uploads`, and the
  store itself survive. The in-pod store is ephemeral by design: a
  recreated pod (janitor reaping, new chat, server restart) has no
  snapshots, and the UI hides the rewind buttons for the messages of
  the lost ones. Note for artifact promises: `process` and `subagent`
  artifacts under `/workspace/processes` and `/workspace/subagents` are
  workspace files too, so a rewind can remove them; the completion
  viewer's transcript lives host-side and stays readable. A killed
  subagent's runner finalize re-copies its artifacts after the
  rollback, so orphan artifact dirs can reappear; they are untracked
  files, not code.
- **Availability** (`available_for(container)`): the recorded
  `pod_init` step result — a pod without the step (failed install) runs
  without rewind.
- **Unleashed availability** (`available_for_host()`): **disabled while
  running unleashed** — the workspace is the launch directory, and a
  "Messages & workspace" rollback would rewrite and delete across it
  (catastrophic when that directory is the user's home), so the gate
  reports unavailable: no snapshots are taken, the WebUI hides the rewind
  buttons, the CLI `/undo` stays inert, and the settings API reports
  checkpoints as off and refuses to enable them. The machinery below
  keeps its tests behind a gate override for a future re-enable.
  `snapshot_host()` and `rollback_host()` use a separate bare Git store in
  the system temporary directory, outside the launch workspace; `.syna/`
  runtime files are excluded from snapshots. When the launch directory is
  the user's home (the temporary directory and home both fall inside the
  workspace) and no outside location is writable, the store falls back to
  the workspace's own `.syna/rewind-store`, which the snapshot exclusion
  and the rollback clean both respect. Nested repositories use
  temporary indexes, leaving their own index and HEAD untouched. All host
  snapshot and rollback operations serialize behind one process-global
  lock — a deliberate correctness-first choice (per-workspace locks are a
  future refinement), and the last-tree cache keyed per workspace is
  bounded by the number of distinct workspaces rather than sessions.

## 8. The browser stack
The stealth browser (Camoufox) behind `web_search` and the `browser`
tool: page viewing and interaction, the host network guard, and search
pacing.

### `src/syna/capabilities/browser.py`

Persistent stealth browser session (Camoufox) exposed as LLM-callable actions.
Renders pages through an accessibility-style walker that emits a compact
line-based view (URL, title, scroll position and numbered interactables), and
dispatches commands (`visit`, `click`, `type`, ...) by numeric element ref.
`screenshot_bytes()` captures the current viewport as PNG
(`Browser.screenshot` is its sync wrapper); `tools.py` copies the bytes into
`/workspace/screenshots/` in the pod (unique per-call filenames) so
`inspect_image` and `share_file` can use them. Browser-side screenshot
failures follow the same 'ERROR:' result convention as the other commands;
pod-side copy failures propagate.

Hardening: hosts whose ad/identity scripts fail under uBlock (which makes
Fandom wipe the page with an error-report modal) are fulfilled with empty
JavaScript (`NEUTRALIZED_SCRIPT_PATTERNS`); popups are only adopted as the
current page right after a user-initiated interaction, unsolicited ones are
closed; renderer crashes are logged and the page transparently reloaded
(`_recover_from_crash`); `read` retries once and returns a diagnostic instead
of an empty string when the document is blank; page errors, JS errors and
failed requests are logged to the dev log; and every tool command's duration
is logged as it finishes through the shared `_tool` dispatch, so a wedged
navigation (one live incident: a host-level TLS outage left `visit` hanging
until the call's deadline) is visible in the log instead of surfacing only as a
bare tool-call timeout.

Budgets and cancellation (the same terminal-timeout treatment as
`web_search`): the tool browser and the search browser are both
`SharedBrowser` instances: the cold Camoufox start runs in a helper thread
bounded by `browser_launch_timeout_s`, so a caller that outlives the budget
abandons the wait, not the start, and the next call finds the browser warm;
concurrent first callers join one construction, a failed constructor is
raised to every waiter with a fresh attempt on the next call, and
`invalidate` drops the instance with a best-effort teardown in its own
helper thread (a session that wedged mid-command cannot be trusted to close
promptly, and no caller may block on it). Each session command, and the
screenshot capture, runs under `browser_command_timeout_s` (default 90,
not Allegro-scaled; a visit's worst legitimate path is a 30 s navigation
plus challenge waiting), raced against the harness's cancel event inside
the browser's own loop (`Browser._bounded`): the event is read in the
calling thread, where the per-call event is thread-local, and whichever
limit arrives first cancels the Playwright task. A command that lands its
result while the stop is being delivered still counts; the result is
returned; the harness stop is answered with `ToolCancelled` (rendered as
the "stopped, nothing is running" notice) and budget expiry with
`BrowserCommandTimeout`; a command that ignores its cancellation for the
acknowledgement window (five seconds, capped at half the harness's stop
grace so a clean ending always lands before the harness would detach) is
abandoned running on the loop, with a done-callback retrieving its
eventual exception so asyncio never logs unretrieved-task noise. Both
cancellation endings
discard the shared session (reset-on-cancel: a command cancelled mid-flight
leaves the page in an unknown state a later command could land on), so the
next browser call starts a clean browser through the launch budget. The
harness deadline for the tool call (`browser_deadline_s`, consumed by
`call_deadline_s` in `parse.py`) is launch budget + command budget + slack;
a bug guard that only fires when the internal enforcement has failed.

Network guard: the browser runs on the host, so all its traffic is
host-originated. A single `context.route("**/*")` handler (`_guard_route`)
is the choke point for every request: ad/identity neutralization and the
`net_guard` policy (public internet only) in one place, independent of
Playwright's route-matching order. WebSocket handshakes cannot be blocked
by routing, so `_on_websocket` kills sockets to non-public destinations the
moment they appear (the Syna server's Origin check is the second layer).
`tool_visit` additionally validates the destination before navigating with a
model-readable error. The visit pipeline absorbs the behaviors of the retired
DrissionPage fetcher (`web_to_markdown.py`, deleted): after navigation it
waits out anti-bot interstitials (`_wait_past_challenge`, `CHALLENGE_MARKERS`;
returning the view even if one persists, so the model can decide), dismisses
blocking overlays (`_dismiss_blocking_overlays`, `OVERLAY_DISMISS_JS`), scrolls
gradually to trigger lazy-loading (`_human_scroll`), and waits until the
visible text stabilizes (`_wait_dom_stable`). Overlay discovery is one shared
in-page function (`_OVERLAY_ROOTS_FN` / `__synaOverlayRoots`, used by the
snapshot walker, `read`'s warning, dismissal, and the click fallback's
containment guard) with two independent nets so no single site pattern is
load-bearing: the semantic net catches native dialogs, Bootstrap-style
modals and `role=dialog` surfaces, walking open shadow roots and same-origin
iframes (consent managers like Usercentrics and justETF's transparent
country warning render inside shadow roots, where `querySelectorAll` cannot
reach); the veil net catches hand-rolled walls whatever their markup, a
visible `position:fixed` element covering ≥90% of the viewport, stacking
above the page (`z-index ≥ 10`), carrying an actionable control, and not
containing the page's `main` (so SPA app shells are not mistaken for walls).
Native `<dialog>` counts as blocking only when `:modal` matches; non-modal
`dialog[open]` panels leave the page interactive and stay uncollapsed.
Bootstrap 3's `.modal.fade.in` naming shows why the layered nets matter:
no class rule would catch it, and the role/veil rules do. All discovery is
read-only observation (`elementFromPoint`, `getComputedStyle`); the only DOM
interaction remains the pre-existing consent-button click. While a blocking
overlay is open, the snapshot collapses to just the overlay's subtree so the
model's next action is dismissing it instead of clicking dead refs
(`snapshot(full=true)` opts out; non-blocking banners keep the full page
with a note line; `read` prepends a warning). Dismissal clicks only
consent-language buttons and pure-dismiss controls (`[data-bs-dismiss]`,
`.btn-close`, Close/Cancel), never Save/OK/submit, which could confirm
something on the user's behalf, and `_click_element` skips auto-dismissal
entirely when the clicked element itself sits inside an overlay, so a model
working granularly inside a consent banner is never overridden to
"Accept all". Clicks self-heal: on Playwright's actionability timeout the
overlays are dismissed and the trusted click retried, then a coordinate
click (after re-centering the scroll so fixed headers cannot cover the
target) and a label/JS click (`FALLBACK_CLICK_JS`) are tried; each fallback
is reported in a note, and a final failure carries the actionability
reason: `describe_pw_error` keeps the first line plus keyword-picked,
deduplicated call-log verdicts ("element is not visible", "<label>
intercepts pointer events"), since the log repeats its boilerplate across
retry cycles and a naive line budget drops the verdict entirely. Consent
managers whose buttons live inside cross-origin iframes (Sourcepoint,
Didomi, Quantcast) are invisible to the in-page walker, so when an overlay
blocks the view the harness scans child frames over Playwright's frame API
(`_scan_frames`, `FRAME_ELEMENTS_JS`) and allocates frame-scoped refs from
a separate range (`FRAME_REF_BASE`), resolved through a Python-side
registry and cleared on navigation; the click chain works on them
unchanged. Tables render as data on both
paths: the compact view's walker suppresses flushes inside `<td>`/`<th>`
(`inCell`) so every `<tr>` emits one line with `|`-separated cells no
matter what block elements the cells contain, and `read` extracts text with
`TABLE_AWARE_TEXT_JS`, an innerText-like walk with the same row convention
(nested tables flatten into their cell); the extraction never mutates the
DOM. WebRTC is disabled via `firefox_user_prefs` (it
bypasses HTTP-layer interception and is a standard IP-leak/fingerprint
surface). Note: interception in this Camoufox build pins the browser to
HTTP/2; HTTP/3 is unavailable in both route and proxy modes (verified
against cloudflare-quic.com); absence of H3 is a common real-world pattern.

### `src/syna/capabilities/net_guard.py`

The browser's network policy: public internet targets only. Blocked ranges
(loopback, RFC1918, link-local incl. the cloud metadata service, CGNAT,
ULA, multicast, reserved, documentation) are an explicit list, independent
of `ipaddress.is_global` version drift. `check_destination` parses IP
literals with the WHATWG URL IPv4 semantics browsers actually apply
(decimal, hex, octal, mixed, trailing dot, shortened dotted forms where
the last label carries the remaining bits, e.g. "127.65535" is
127.0.255.255), and resolves hostnames at decision time
through the guard's own DoH endpoint (`net_guard_doh_uri`, default
dns.google's JSON API over HTTP/1.1) so a poisoning resolver cannot tilt
the decision, with the system resolver as fallback (the view the
browser's TRR mode 2 falls back to as well) and a short-lived cache,
blocking names that resolve to any private
address, which closes casual DNS rebinding; a fast-flip rebinding
adversary can still race the browser's own second resolution, which is
why the Syna server independently validates the Host header, Origin, and
token. Resolution failures pass (the
connection fails anyway). `check_url` guards http/https/ws/wss and lets
scheme-less payloads (data:, about:) through. Config:
`browser_allow_private_networks` (default false) and
`browser_allowed_hosts` (exact hostnames, e.g. a local dev server).

### `src/syna/capabilities/web_search.py`

`search(query, delay_s=1)`: searches the query through the stealth browser
(Camoufox) against server-rendered endpoints, trying engines in order
(DuckDuckGo html, DuckDuckGo lite, Bing, Mojeek) until one returns results,
with per-engine redirect unwrapping (DuckDuckGo's `uddg=` wrapper, Bing's
base64 `/ck/a` redirect) and an AD-loaded warm browser kept for the process
lifetime. URLs are not queries: a URL-shaped `query` returns a one-line hint
pointing at the browser tool's `visit` command. A previous ddgs-based
implementation was dropped: its plain-HTTP
engine fleet was blocked or challenged (google 403, brave 429, DuckDuckGo
202 anomaly pages, startpage bot walls), its only working engine (yahoo)
failed 60% of the time, and every failed attempt was bot-shaped traffic
that risked the IP's reputation, which would also poison the stealth
browser. Navigations carry a same-site referer, and an engine that serves
a captcha/challenge page (detected by widget selectors or marker phrases)
is paused for a randomized 15-30 minute cooldown instead of being
re-requested on the next search; repeated visits to a host that demands
verification are the repeat-offense pattern that hardens soft challenges
into IP bans. The search is self-timed and never detached: it blocks until
it completes, fails, or runs out of one of its own budgets. Starting the
stealth browser from cold gets `browser_launch_timeout_s` (default 120, not
Allegro-scaled; a cold start is startup, not search work, and its duration
varies with OS cache state; one live incident had a first-of-day cold start
take 31.5 s and lose its results to a 30 s detach). The constructor runs in
a helper thread so the budget bounds the wait rather than the process: a
caller that outlives the budget raises cleanly while the helper keeps
starting the browser, and when it lands the next call finds it warm; the
in-flight attempt is shared state, so concurrent callers wait on the same
construction instead of racing a second one, and a failed constructor is
raised to every waiter with a fresh attempt on the next call. The engine
chain gets `web_search_timeout_s` (default 60,
not Allegro-scaled), enforced cooperatively: each navigation's Playwright
timeout is capped by what remains of the budget (`min(30 s, remaining)`),
so expiry stops the chain within that navigation, and the pacing and
inter-engine sleeps end early through the harness cancel event. The random
pacing sleep in `[delay_s, 1.5*delay_s)` before every request (fixed waits
are a fingerprint of their own) and the request share a process-wide lock,
so searches from concurrent sessions serialize and stay at least `delay_s`
apart instead of firing together: a queued search waits for the running
one, which always finishes within its budgets, instead of overlapping or
failing fast. The lock's wait cap (launch budget + search budget + slack +
stop grace) outlasts every legitimate hold, so exceeding it means the
running search wedged past every budget, and the waiter fails with a clear
"appears stuck" error. The harness deadline for the tool call
(`search_deadline_s` in `web_search.py`, consumed by `call_deadline_s` in
`parse.py`) is composed to outlast all of it: the lock's wait cap plus
the searcher's own budget and slack, because a queued search spends its
deadline waiting for the lock before its own budgets even start; it is a
bug guard that only fires when the internal enforcement has failed. Every
engine attempt, result count, lock wait, and
the cold-start duration are logged, because a silent chain is undiagnosable
after the fact. Page visiting and conversion
live in `browser.py` (`visit`/`read`): there is exactly one website viewer,
so the model can move from viewing a page to acting on it in the next tool
call.

## 9. The web server

The FastAPI application: per-client session records, the event log and
WebSocket replay, uploads, the speech and image endpoints, and the
hardened local-only boundaries.

### `src/syna/server.py`

FastAPI app. One `SessionRecord` per client id owns an `AgentSession`, an
optional dedicated container (registered thread-locally in the record's worker thread),
event queues, an event log for WebSocket replay, a pending interaction
question, and shared-file downloads (when a finished `share_file` event
carries `structured_output` metadata, matched via
`session.shared_file_metadata()`; normal mode copies the pod path to the host
and pushes a `file` event the client renders as a download; worker teardown
releases the container and model client; `share_file` recreates the session
temp dir if it was removed externally). The session inbox is a
`collections.deque` under a `threading.Condition` rather than a `queue.Queue`,
so queued messages can be addressed by their client-generated ids.
`send_queued_now` promotes one from the inbox to a pending injection while
the worker is busy (or back into the inbox when idle) and logs a
`queued_message_state` (`state: "fast"`) event. `revert_queued_message`
withdraws a pending injection, appends it back to the inbox, and logs the
slow state; an item already in the inbox only gets the state broadcast.
`cancel_queued_message` deletes the item from either the inbox or pending
injections and logs `queued_message_removed` even for a stale id so every
client clears the pill and replay cannot resurrect it. If the container
engine is down, the dequeued message goes back to the head of the queue and
bring-up retries after a pause instead of the message being dropped.
Messages typed while a pending interaction awaits are answers, not queue
items. During a turn the record registers an interaction responder that
pushes a persistent `interaction_request` event and blocks on the pending
answer queue; `interaction_resolved` closes the WebUI prompt. The WebSocket
handler resolves the question on an `answer` message or treats a plain
`message` as the typed answer instead of queueing a turn (the message's
Allegro flag and client id are captured at enqueue time in
`_inbox_item_from_message`; a `queued: true` `user_message` event docks the
client's slow-queued pill, and the worker re-pushes the message without the
flag when it dequeues a queued item, turning the pill into a chat bubble;
injected messages are announced by the session itself at the moment they
enter history). `command` messages route through `_handle_web_command`:
the `WEB_COMMANDS` whitelist is the authoritative gate for what the web
UI's client-side registry may send — a whitelisted command enqueues an
inbox item the worker runs strictly between turns (`compact` calls
`session.compact_now()`), while unknown names and submissions during a
pending question are refused with an error event. Session `usage`
events keep exactly one replace-in-place entry in the replayed log
(`push_usage`): the top-bar chip restores the session's latest numbers
on a reloaded page, a new chat starts from an empty log, and the
per-request events never flood the replay cap or evict real chat rows.
After every turn the worker re-enqueues undelivered
injections. `stop`,
`new-chat`, and teardown release the pending interaction so
the blocked tool unwinds as a failed call. `GET /api/image/{client_id}`
serves images for inline rendering: normal mode accepts only image files under
`/workspace`; unleashed mode accepts images under the launch directory. Sources
over 50 MB are rejected, images
that fit the 1024x1024 box and stay under 5 MB are served untouched
(animations survive), everything else is downscaled into the box and
converted to PNG; each request gets a fresh copy (LRU-capped at 32) with
`Cache-Control: no-store`, so regenerated images are never served stale,
and a `download` query parameter serves the image as an attachment for the
UI's per-image download button.

Request-safety boundaries: `POST /api/upload` writes only inside the
host workspace in unleashed mode (a `dest` resolving outside it is
refused with 400) and refuses uploads past `MAX_UPLOAD_BYTES`; a cold
container wait and the setup installer/sanity routes run their blocking
work through `asyncio.to_thread` so the event loop keeps serving other
sessions; `save_settings` accepts only whitelisted config keys
(`SETTINGS_CONFIG_KEYS` — keys like `server_host` or `log_file` are
security-relevant and refused) and treats a masked API key as "keep the
stored key"; `GET /api/settings` and the setup page return the key in
masked form only; `_pump_events` logs when a connection's pump stops.
A janitor coroutine reaps idle, disconnected sessions (its pass is
guarded: a raising teardown is logged and skipped, since a dead janitor
would leak every later session). In unleashed mode
the worker skips container startup and teardown, uploads land in the host
workspace, host files are copied into the session download cache, and each
session's background registry is keyed by its runtime identity.
`index()` serves
`chat.html` (read once per process and cached) and injects
`window.SYNA_CONFIG` (UI limits, voice availability,
the configured initial voice-mode state, and the per-process `auth_token`;
`</` is escaped so no value can close the script tag early). Speech
endpoints: `POST /api/speech/transcribe` (multipart clip to text) and
`POST /api/speech/synthesize` (JSON text to audio in the configured format;
'pcm' replies are wrapped in a WAV container server-side). `main()` starts
the server through `run_server()`, which installs the Windows console
control bridge from `windows_console.py` before uvicorn runs so Ctrl+C and
Ctrl+Break reach shutdown even when Python's signal path misses the event
or the process inherited the ignore-Ctrl+C flag. The uvicorn subclass
`_ShutdownAwareServer` announces the signal itself — to the syna log
file and to uvicorn's console logger, so the terminal shows
`Shutdown signal received ...` before uvicorn's own "Shutting down"
line, and a second press (uvicorn's force quit: running tasks are
cancelled and the lifespan cleanup is skipped) logs
`... forcing exit ...` — and `timeout_graceful_shutdown`
(`shutdown_graceful_timeout_s`, default 10) bounds the wait on
lingering connections to ten seconds, so an unclosed browser WebSocket
cannot make Ctrl+C look ineffective. Session teardown also cancels the
active turn and wakes the session worker, and the tool-call harness wires
that turn cancel event into the running tool's cancel event, so a long
turn no longer keeps the shutdown join waiting for its tool deadline.
On Windows this matters: Windows Terminal treats Ctrl+C as copy whenever
text is selected in the pane, so a server that "ignores" Ctrl+C is usually
one with a selection hanging around: press Esc to clear it, or use
Ctrl+Break, which uvicorn also handles. The log is still the
discriminator: shutdown lines present means the signal arrived and
something hung afterwards; no shutdown lines at all means the handler
never ran. Closing the terminal window is the fallback; the pod containers
are stopped the next time a server starts (the stale-socket heal covers
the unclean shutdown).

Background work surfaces: after the pod starts, the session record
registers the registry's `event_sink` (subagent streaming as
non-persistent `subagent_message` events) and `completion_sink` (a
persistent `background_done` event plus the model-facing notice,
routed by parentage: a record spawned by the top-level agent is
enqueued into the inbox as a harness notice, waking the idle worker or
queueing behind an active turn; a record spawned by a subagent is
injected into that subagent's live turn via `queue_injection` — the
viewer shows a small muted "notice" entry when the session applies it
(an applied injection emits an `injected_notice` event; a dropped one
shows nothing) — and is dropped,
never re-routed upward, when the parent is settled or gone; both
routes are suppressed entirely when a report already collected the
outcome). `GET
/api/background/{client_id}/process/{id}/output?stdout_offset=&stderr_offset=`
returns incremental base64 chunks plus sizes, state, and `killed_by`
for the process viewer (tail runs before the size probe, so no chunk is
ever duplicated); `GET
/api/background/{client_id}/subagent/{id}/events` returns a subagent
viewer's history; `GET /api/background/{client_id}/list` returns every
registered process and subagent with its state and spawn time, oldest
first, for the top-bar indicator and its list modal. The WebSocket
accepts `process_kill` and
`subagent_kill` messages from the viewers' stop buttons, run off the
event loop. Teardown (`new-chat`, janitor, shutdown) stops running
subagents and drops the session's registry; the pod's processes die
with the pod itself.

Rewind (the web UI's undo): gated by the `checkpoints_enabled` setting
(off by default). When on, the worker snapshots the workspace through
`capabilities/rewind.py` before every user-message turn (background
notice turns are exempt — they are not user messages) and the session
records a rewind point keyed by the message's client id, emitting a
persistent `rewind_state` delta event (`added`/`removed` id arrays,
decorated with availability: the setting, the pod, and its prepared
store) that clients apply in order and converge on. A `rewind`
WebSocket message is honored between turns only: while idle it is
enqueued as a `rewind` inbox item, so it runs strictly after the
previous turn; while a turn is busy it takes the stop button's path
(`session.cancel()` plus releasing a pending question) and parks as
`pending_rewind`, which the worker executes right after the turn ends —
cancel first, rewind when the stop lands. Execution is ordered:
`_execute_rewind` resolves the point, and for "Messages & workspace"
stops the pod's background work first (each record is marked collected
before the kill, so the exactly-once machinery suppresses the
model-facing notice — the rewound timeline never knew about the work —
while a synthetic `background_done` keeps the panel honest; processes
are killed blocking-bounded, subagents gracefully with a bounded settle
wait, and the sweep repeats so a dying subagent's last-gasp spawn is
caught), then restores the workspace snapshot (a foreign-pod snapshot
or a failed restore leaves every message in place and pushes an error
toast); only then does the session truncate history at the chosen
message (deleting it and everything after, purging the later rewind
points, the pending failures, and pending injections) and append the
rewind notice the model reads next turn. The inbox is then cleared of
everything queued but not started — rewind requests already in the
inbox survive, so a click during the busy-clear window is never
swallowed — the persistent event log is cut at the chosen message's
`user_message` event, and a persistent `history_rewind` event (the
message's id plus its original text) rebuilds every connected client:
they drop the transcript from the bubble on and refill the input for
editing and re-sending. A recreated pod clears every point at container
start — snapshots live inside the pod, so a new pod invalidates all
stored trees at once.

Server auth (hardened boundaries): `main()` generates a per-process token
(`AUTH_TOKEN`, `secrets.token_urlsafe`); the HTTP middleware then requires
it on `/api/*` (header `X-Syna-Token` or `token` query; the query form
exists for `<img>` and download links, which cannot set headers) and
rejects requests whose `Host` header is not the configured loopback
binding (a DNS-rebound page's requests carry the attacker's domain). The
WebSocket endpoint rejects foreign `Origin` handshakes and requires the
token in the query (a missing Origin comes from the file:// fallback and
still needs the token; uvicorn's access log records the query string, so
the log file contains the token; local, process-private). CORS and the
WebSocket Origin check are pinned to the server's own UI origin
(`TRUSTED_ORIGINS`, the configured `server_port` on the loopback hosts):
another local port hosts some other application, whose pages must not
read the token-embedding HTML shell or open the WebSocket; the old
any-loopback-port regex allowed exactly that drive-by. `/` and
`/vendor/*` stay open so the page can bootstrap and learn the token. With
`AUTH_TOKEN` unset (embedded use, tests) every check is disabled; the
client sends `withToken()`/`authHeaders()` everywhere regardless. The
client id is sanitized in `get_or_create_session` (uploads included), not
just on the WebSocket path. Accepted residual risks (documented, not
fixed): the single shared browser means pages visited in one session
share profile/cookie state with others; from inside the pod, `curl` can
reach the podman bridge gateway interface of the host (the Syna server
binds loopback and is unreachable that way); pod egress policy is a
separate topic.

## 10. The web UI

The chat page and the setup wizard, built from `webui/` sources into
generated assets by `scripts/build.py`. Client narration lives in
[Voice and narration](#11-voice-and-narration).

### Sources and build

`src/syna/assets/chat.html` and `src/syna/assets/setup.html` are GENERATED by `scripts/build.py`: never edit them directly. The
sources live in `webui/`:

- `webui/index.html`: chat page skeleton with `{{CSS}}` and `{{JS}}` markers;
  `webui/index-setup.html` + `webui/css/setup.css` + `webui/js/setup.js` are
  the first-run setup wizard.
- `webui/css/`: style blocks (`base`, `ambient`, `chrome`, `chat`,
  `background`, `composer`, `voice`), inlined in that order. The UI is dark-only:
  `base.css` defines a single dark palette (`color-scheme: dark`), and
  no `prefers-color-scheme` branches remain anywhere in `webui/`.
- `webui/js/`: script blocks (`ambient`, `sfx`, `markdown`, `chat`,
  `speech_chunker`, `voice`), inlined in that order. The background light field (`ambient.js`)
  blends three states, `idle`, `thinking`, `tool`, through per-frame
  weight easing; while the model narrates aloud, `voice.js` pins the state
  to `tool` and releases it back to the computed state when the speech
  ends, so narration enters and exits with the same fluid crossfade. The
  activity AUDIO layer (`sfx.js` heartbeat/notes, driven by the same
  `data-ambient` attribute) stays silent while `Voice.speaking` is true:
  the voice is the only sound. Voice context pills ("Listening..." while
  recording, "Transcribing..." while the finished recording is being
  transcribed and sent: the pill the old flow dropped, leaving the user
  waiting in silence, and "Tuning up, please wait..." while a narrated
  reply's speech is being generated, before the reply's text is revealed)
  reuse the `.inline-status` styling with smooth grow-in/collapse
  transitions and are cleared on every fresh session.

`python scripts/build.py` replaces each marker with the corresponding source file
wrapped in a `<style>`/`<script>` tag. Two cascade/scoping gotchas:

- Cross-script communication must go through `window.*` properties: each JS
  source becomes its own `<script>` block, so a top-level `const` in one is a
  global lexical binding that other blocks can read by bare name but that
  does not exist as a `window` property (e.g. `voice.js` explicitly publishes
  `window.Voice`).
- Direct children of `#chat` are styled by `#chat > *` (`margin: 0 auto`,
  ID specificity). Any per-child rule that overrides those declarations must
  carry an ID too, or it silently loses the cascade; this bit the collapsed
  `.tool-overflow` wrapper's negative margin (see-more pill jump).
- Spacing constants must stay in sync by hand: `#chat { gap: 10px }`,
  `.tool-overflow { gap: 10px }`, its collapsed `margin-top: -10px`, and
  `CHAT_GAP = 10` in `js/chat.js` all encode the same row gap.
- `#chat > *` and `.tool-overflow > *` carry `flex: none`. Both containers
  are flex columns with a definite height, so any child that sets
  `overflow: hidden` (every height-animated element does, for clipping)
  would otherwise get an automatic minimum size of 0 and be flex-shrunk to
  the viewport instead of overflowing: height measurements taken mid-
  animation returned the shrunk size and the container "jumped" to its true
  height the moment the animation cleared `overflow` (the see-more expand
  and detail grow-in jumps). With `flex: none` the containers scroll, as
  their `overflow-y: auto` intends.

### Performance

- Rendering cost stays flat as conversations grow: chat children carry
  `content-visibility: auto` (offscreen messages skip layout, paint, and
  backdrop-filter), WebSocket history replay is batched into 8ms
  animation-frame slices with entrance animations suppressed until
  `history_done`, and per-event work is O(1) via tracked references
  (`runningToolRow`, `openFileGroup`, `thinkingRow`) instead of whole-chat
  DOM scans. The ambient canvas animation pauses on `visibilitychange`.
  Profiled before/after on a 120-turn synthetic history (Chromium trace):
  replay wall time 11.0s → 6.4s, JS time −73%, style recalc −81%, zero
  long tasks after the fix. Because a freshly inserted child measures at
  its intrinsic-size placeholder until the next rendering pass, `growIn`
  marks entering elements `.entering` (exempted from content-visibility)
  so entrance animations measure and reveal the real height. `.entering`
  also pins `transition-property` to `opacity, filter` while it is on:
  the `@starting-style` transform slide would otherwise run concurrently
  with `growIn`'s height/margin motion on a different curve and duration,
  kinking the entrance mid-flight. When motion is skipped (reduced
  motion, or nothing to reveal), `.entering` still covers one painted
  frame — dropping it immediately would let content-visibility show the
  next frame at the placeholder size, and the element would flash tall
  and snap to its real height. After `history_done` the WebSocket sends
  one live `busy`/`ready` event reflecting the worker's actual turn
  state: the persisted log ends on the last persistent event (often a
  "Thinking..." status notice, as busy/ready are non-persistent by
  design), which would otherwise leave the stale pill up forever after
  a reload.

### Client behavior

File uploads share one client path: the composer's attach button, a file
dropped anywhere on the window (a fixed `#drop-overlay` appears while a file
drag is over the page), and images pasted into the message box all feed the
same `uploadFiles()` helper, which posts each file to
`POST /api/upload/{client_id}`. Non-file drags (text, links) and directory
drops are ignored.

- Clicking a finished tool row (or a compaction row) toggles a
  `.tool-detail` container inserted after the row: one scrollable, capped
  section per data kind ("Call": the block's exact JSON, "Output": the
  tool result; "Summary" for compactions), each with its own copy button.
  Sections are created on click and destroyed on collapse (no persistent
  DOM, no fetches); the server caps each field at 6000 characters with an
  ellipsis, and the full text stays in the message dump and the log.
- Compaction summaries render as tool-call-style rows (`.compaction-row`,
  history icon) that join the surrounding tool run, so they hide under
  "See more" with 3+ consecutive rows and open the same detail view.
- "See more"/"See less" is a two-phase choreography with pre-measured
  heights: expanding animates only the wrapper height (the button glides,
  rows held invisible), then fades all rows in simultaneously; collapsing
  fades all rows out simultaneously (button in place), then glides the
  height closed. Interrupting a phase cancels it and reverses cleanly.
- All state-changing API calls carry the per-process server token
  (`withToken`/`authHeaders`): the WebSocket URL, fetches, inline pod
  images (`<img>` cannot set headers; query param), and file-download
  chips. The token arrives via `SYNA_CONFIG` from the served page.
- The composer carries an Allegro pill (`#allegro-btn`, `queue_music`
  icon + label) left of the send button: a speed-mode toggle remembered
  in localStorage (`syna-allegro`), collapsed to an icon-only circle
  below 640px. The flag rides every `message` event; the pill is
  disabled while busy. Toggling plays a dedicated ascending/descending
  Sfx pair (`allegroOn`/`allegroOff`, `ui` category) and re-triggers the
  shared `icon-pop` animation; both the sound and the animation respect
  the existing conventions (sound-button click exclusion, reduced-motion
  opt-out).
- The settings modal closes with a read-only collapsed "Allegro Mode"
  section (same `settings-details`/`settings-group` styling as Advanced
  Runtime Settings, one `.settings-note` paragraph): it states the
  Allegro runtime profile with live numbers computed from the loaded
  config. Nothing in it is editable; the mode is toggled from the
   composer.
- The always-visible "Permissions" category lists every action tool with
  an Allow/Ask/Deny dropdown. Values are shared across normal and unleashed
  execution, default to Ask, and save through the normal settings endpoint
  before the server restarts. Ask presents a per-invocation WebUI prompt;
  CLI prompts use the terminal responder. Workflow tools (`think`,
  `ask_user`, `wait_for`, `review_work`) do not have policy controls, and
  a subagent's approval prompt is prefixed with `[subagent '<id>']` so
  the user can tell who is asking.
- The Voice settings category carries a "Continuous conversation"
  dropdown (server config key `continuous_conversation`, default off,
  applied on Save and Restart like every other field): in voice mode,
  the microphone automatically reopens after each reply reaches the
  chat. A narrated reply arms the auto-listen when its text is revealed
  and opens the mic only when the narration drains; never while Syna
  is still speaking, which would record her own voice; an un-narrated
  reply opens it immediately. User-initiated stops (composer Stop,
  voice mode off, new chat) clear the armed auto-listen, and a reply
  that hears nothing does not loop: with no message sent there is no
  new reply to listen after.
- The composer area ends with a small centered cursive disclaimer:
  "Syna is an AI agent; she can make mistakes. Review her outputs and
  files before acting on them."
- The composer's placeholder hints at slash commands:
  "Message Syna... (/help to view commands)". Inputs starting with `/`
  route through a client-side registry (`SLASH_COMMANDS`): `/help`
  renders the command list locally (a styled block mirroring the
  terminal's help format — description line, then the indented
  `/command` usage), anything else is sent as a `command` message for
  the server's `WEB_COMMANDS` gate, with the same queueing semantics
  as messages; unknown names get a local error row pointing at /help.
  A plain-node drift-guard test (`tests/js/test_slash_commands.cjs`)
  asserts every non-local registry entry exists in the server
  whitelist and that `/help` never reaches it.
- A session usage chip sits centered in the top bar (`#usage-chip`,
  absolutely centered between the brand and the action buttons): it
  shows the running session's context use as a share of the model's
  window — "7k / 1M", the last request's prompt tokens over the real
  context window the models list reports (OpenRouter, Go, and Vercel
  AI Gateway), or just "7k" while the fetch is pending, after a failure,
  or on an endpoint without one. The chip also shows the session's
  cumulative cost ("7k / 1M · $0.0003"; two decimals at $0.01 and above,
  four below). On OpenCode Go the binding allowance meter
  ("Go 63%", hover-titled with
  the meter name and its reset time) takes the cost segment's place,
  because within the allowance every request bills 0 to the balance;
  with Extra Usage the balance is billed again, so a non-zero cost keeps
  its dollar segment beside the meter. On Vercel AI Gateway the cached
  Token Pass credit balance ("Token Pass $12.34", hover-titled with its
  monthly reset time and the active 5-hour window usage) sits beside
  the session cost.
  The chip is fed by
  `usage` events (one per main turn-loop request, plus one per
  forwarded subagent request cost — see
  [Subagent cost bubbling](#6-the-agent-loop)) that keep exactly
  one replace-in-place entry in the server's replayed event log: a
  reloaded or reopened page restores the chip with the session's
  latest numbers while the server session still exists, and a new
  chat starts from an empty log and an empty chip.
- Tool-row headers read the parsed `arguments` of the event (per-tool
  primary key) instead of regex-parsing the repr signature, which broke
  on commands containing single quotes (Python repr switches to double
  quotes and the first single-quoted span won, e.g. heredoc commands
  showing "EOF"). The signature parser remains only as a replay fallback.
  The dispatch tools (`process`, `subagent`) render their collapsed
  label from the call's `action` ("Spawned process", "Checked
  subagent", ...); for spawns without an explicit `name` the label
  starts bare and gains the auto-generated name from the spawn result
  (`structured_output`) when the row settles, matching the reported
  artifact paths.
- Images in Syna's replies (`![](/workspace/....png)`) render inline:
  `applyImagePolicy` rewrites pod-absolute sources to
  `GET /api/image/{client_id}?path=...&v={Date.now()}` (lazy-loaded, with an
  "unavailable" fallback chip), while remote `http(s)` sources are
  converted to plain links and never fetched: a page could otherwise
  make Syna embed an image whose URL exfiltrates data. The per-render
  `v` query exists because Chromium's memory cache reuses a same-URL
  image within the same tab without honoring the endpoint's
  `Cache-Control: no-store`, which once showed a stale image when a
  later message embedded a regenerated file under the same pod path;
  a unique query per render makes every embed fetch, and the endpoint
  copies from the pod per request, so each fetch is current. Pod images
  are
  also wrapped in an `.inline-image-frame` carrying a download button
  (revealed on frame hover, check-mark feedback like the copy buttons);
  clicking it navigates the same (already-busted) URL with
  `&download=1`, which the
  server answers with `Content-Disposition: attachment`. Message
  download/copy behavior is untouched.
- When Syna calls `ask_user`, the composer slides down and a question
  panel slides up in its place (choices capped in height and scrollable,
  an always-appended "Other: Type your own response" choice, and a stop
  button). Picking a choice answers the pending tool call; "Other"
  restores the composer in send mode so the next typed message resolves
  the question (the server intercepts it; no new turn starts). An empty
  choices array renders the question inline and keeps the composer in
  send mode. During history replay the question renders statically and
  is re-docked after `history_done` if still unanswered; stop, new chat,
  and disconnects all clear the panel.
- A message typed while the agent is busy never enters the chat. The
  server tags its `user_message` event with `queued: true`, and the
  client docks it as a pill right on top of the input field
  (`#queue-dock` in the footer, one `.queue-pill` per queued message:
  truncated preview plus cancel, edit, and a state action button). Slow
  queued pills are labeled `QUEUED` and show cancel, edit, and send;
  fast queued pills are labeled `SENDING...` and show cancel, edit, and
  revert. Every message carries a client-generated id, echoed on every
  event about it, so the matching pill becomes a chat bubble the moment
  the message actually reaches history: either when the worker dequeues it
  for a new turn, or when a fast-queued injection lands mid-turn. Send
  promotes the message to fast queue (the server moves it to pending
  injections and broadcasts the fast state), revert returns it to slow
  queue, and both state events replay on reconnect. Cancel removes the
  pill and tells the server to delete the message from the inbox or
  pending injections; edit does the same and puts the message text back
  in the composer for editing and requeueing, so an editing message no
  longer exists in either queue. While Syna is waiting for an `ask_user`
  answer the send action disables with an explanatory tooltip, since slow
  delivery can only happen after the question is resolved; cancel, edit,
  and revert stay available. Reconnects rebuild the dock from the event
  log (queued pill events first, state changes, then their delivery or
  removal event); new chat and disconnects clear it. The old in-chat
  `.queued-tag` is gone.
- Background work has its own viewing layer (`background.css` plus a
  `chat.js` section). Clicking a finished `process`, `subagent`, or
  `wait_for` tool row opens a shared modal instead of the inline
  detail: the id comes from the spawn's structured output (`name` key)
  or the row's `name` argument (a `wait_for` row resolves its kind by
  asking the subagent endpoint first). The process view polls the output endpoint every
  second, appends base64-decoded chunks into two labeled panes
  (stdout/stderr) that auto-follow while pinned to the bottom and trim
  themselves past a cap; until the first chunk arrives the body shows a
  muted "No output yet." note instead of an empty box (removed by the
  first append); the subagent view fetches the recorded event
  history once, renders it as simplified message rectangles (goal,
  assistant text, compact tool rows), and appends live
  `subagent_message` events by sequence number. Both carry a
  full-width Stop button in a footer below the output, sending
  `process_kill`/`subagent_kill` over the WebSocket. The button doubles
  as the termination indicator: once the work ends it is disabled,
  restyled as a faded red dotted card, and shows the short outcome
  (`Stopped by user`, `Stopped by runtime cap`, `Exited 0`,
  `Ended with error`, `Finished`) — the header state chip hides then,
  so the outcome appears exactly once. Completion also arrives as a
  persistent `background_done` event; it renders no chat row (the
  outcome lives in the work's tool row and the viewer modal), it just
  refreshes the list and the open modal.
- A top-bar `list_alt` button left of the settings icon appears once
  the chat has spawned its first process or subagent and stays visible
  for the chat's lifetime (a new chat tears the registry down and
  clears it; so does closing the app). It is fed by the list endpoint
  (polled every 4s, refreshed instantly on spawn and completion
  events). It opens a two-tab "Background work" modal (Subagents /
  Processes) of rectangular cards sorted by spawn time — running items
  first, a separator, then finished items; each card shows the name, a
  command/goal snippet, and a state chip with the elapsed runtime, and
  clicking one opens the regular viewer modal for it.
- Tool-activity sound fades: a running tool row arms the wait fade
  (`Sfx.beginToolWait()` on the row, disarmed when it settles), and
  entering the tool ambient state with the fade armed schedules the
  tool-loop beat's fade to silence over 15 seconds; every tool-call
  event pokes `Sfx.poke()`, which ramps the gain back up and restarts
  the fade. A long `wait_for` goes quiet instead of looping; the next
  tool activity brings it back, and ambient state changes re-sync the
  gain. Narration reuses the tool ambience without arming the fade, so
  spoken replies keep the beat.
- Rewind: every user bubble stores its message id
  (`data-msg-id`); persistent `rewind_state` delta events stream the
  pod's availability plus added/removed message ids, and user bubbles
  on the live list show an `undo` hover button styled like the
  model bubbles' copy buttons. Clicking it opens the "Choose what to
  revert" modal — three stacked wide buttons, "Messages only",
  "Messages & workspace", "Cancel" — and the choice sends a `rewind`
  message over the WebSocket (while busy the status pill shows
  "Stopping...", since the rewind rides the stop path). A persistent
  `history_rewind` event applies the server's decision everywhere: the
  chosen bubble and everything after it leaves the transcript, the
  queue dock and any pending question clear, and the input is refilled
  with the rewound message's original text (overwriting any draft) for
  editing and re-sending or deletion. Reconnects replay the log's
  `rewind_state` and `history_rewind` events in order, so every tab
  converges on the rewound timeline; the feature is opt-in through the
  settings dialog's Checkpoints section (`Enable checkpoints`, default
  No), and a session without it never lists ids, so the buttons stay
  hidden.

## 11. Voice and narration

Voice mode end to end. The server exposes transcription and synthesis
endpoints backed by OpenRouter's audio API (below); the browser records,
transcribes, and narrates replies aloud. The `voice.*` settings live in
the [Configuration](#3-configuration) tables, and the narration lab for
manual testing in [Testing](#12-testing).

### `src/syna/capabilities/speech.py`

Voice transcription and synthesis through OpenRouter's OpenAI-compatible
audio endpoints. `SpeechSettings` (frozen dataclass) carries the models,
voice, response format and locale from `.env`; `transcribe_audio` posts a
base64 clip to `/api/v1/audio/transcriptions` and returns text;
`synthesize_speech` posts text to `/api/v1/audio/speech` with the configured
`TTS_RESPONSE_FORMAT` and returns a `SynthesizedAudio` (bytes plus MIME
type); `wrap_pcm_in_wav` containers headerless 16-bit mono PCM samples
(24 kHz) into RIFF/WAVE so browsers can play them, passing through responses
that already carry a RIFF header; `audio_format_for` maps an upload MIME type
to an audio format and `audio_format_for_path` maps a file extension to the
same format for the `speech_to_text` tool; `transcribe_audio` takes an
explicit `language` hint (None omits the field so the model auto-detects);
`client_configuration` collects
the settings the web client needs for voice mode. `MAX_TTS_INPUT_CHARS`
(4000) bounds one synthesis request; measured against the endpoint:
~1000-character chunks work reliably, a ~19000-character request answered
with an opaque provider 502 ("empty audio stream"), and `text_to_speech`
rejects longer inputs up front with an error that says to split the file,
converting a mysterious provider failure into a one-step self-correction.
Failures raise
`SpeechError` with a user-safe message.

### Narration flow

Narrated replies no longer appear while their speech is being
generated. When a `model_message` will be narrated, the client calls
`Voice.narrate(content, reveal)`: the "Tuning up, please wait..."
pill appears immediately, _before_ the response exists in the chat,
and the bubble is rendered when the first chunk's audio arrives
(playback starts), the first chunk fails (error row), or the
configured `voice.narration_reveal_timeout_ms` (default 30 s)
elapses, whichever comes first; on timeout every in-flight synthesis
is aborted and its audio dropped. A newer narrated reply supersedes
a still-waiting one by revealing its text immediately. History
replay is unaffected: replayed messages render directly.

Long replies are synthesized as chunks, not as one request:
`speech_chunker.js` (`window.SpeechChunker`, DOM-free, also exported
for Node) reduces the speakable text to ordered chunks of at most
~1000 characters cut at sentence boundaries. Sentences come from the
ICU-backed `Intl.Segmenter`, which handles decimals, "a. m.",
ellipses, URLs, versions and inline enumerations natively; plus a
~28-entry merge list that re-glues ICU's single weakness, a title
abbreviation before a capitalized word ("El Dr. García"); engines
without `Intl.Segmenter` fall back to terminator scanning with the
same merge list. `speakableText` strips what must not be spoken:
code fences, images, raw URLs, LaTeX math (inline `$...$` only when
it carries LaTeX syntax, so "$3.50 - $5" survives), and emoji
including flags. `voice.js` dispatches chunks through a window of 2
in-flight synthesis requests and plays them strictly in order, the
first one the moment it is ready; synthesis runs several times
faster than playback (measured on Gemini TTS: ~12 s to synthesize a
~1000-char chunk against ~55 s of audio it produces, so the queue
cannot underrun). A chunk that errors, is
refused, or fails to decode is skipped with an event row while the
rest continues; the composer's Stop button, new chat, the ask-panel
stop, voice-mode off, and disconnects all call `Voice.stop()`, which
aborts in-flight synthesis, revokes the queued object URLs, and
silences playback.

## 12. Testing

All suites are plain scripts runnable with the project venv
(`.venv\Scripts\python.exe tests\<file>.py`) and require no Docker:

- `tests/test_json_protocol.py`: native protocol tests: tool schema generation
  from `tools.py` via `tool_schemas.py`, argument decoding and signature validation,
  batch stop-on-failure with skipped statuses, think tool results and signatures,
  structured output events, and channel sentinel/marker escaping. Also covers the
  `structured_output` event contract: dict-returning tools carry their raw return
  value on the finished event, string-returning tools do not, and
  `session.shared_file_metadata()` matches only well-formed finished `share_file` events.
  The double-escaped-quote repair pass is covered too: a GLM-shaped payload
  repairs and executes, strictly valid payloads are never rewritten, and
  unrepairable errors quote the raw arguments around the failure position.
- `tests/test_editor.py` - line-editor validation for flat operations:
  valid and combined edits apply; `text` treats newlines as line splits and
  ignores one trailing newline; non-array, empty, non-object, missing or
  unknown `operation`, nested old shapes, legacy field names, stray keys
  owned by other operations, missing keys, wrong field types, invalid
  ranges, out-of-bounds lines, overlaps, mixed `create`, and ambiguous
  `replace_string` matches each get their tailored error and leave the
  file untouched; multiple problems are reported together; CRLF style and
  a missing trailing newline are preserved; non-UTF-8 bytes survive
  unrelated edits byte-exactly; line numbering matches `grep -n` on
  form-feed content; and the applied-diff return is covered, including an
  empty no-change diff and the bounded head-and-tail view at
  `DIFF_MAX_CHARS`.
- `tests/test_tool_feedback.py`: session-level loop: history wiping after
  success, abort after 3 consecutive failures, `<tool_results>` marker
  format, parser warnings surfaced as harness notices, think+respond turns,
  step-budget warning (with the shared-files ledger, populated and empty),
  final status report delivered at exhaustion (and the
  error path when the final reply holds no valid `respond`), repeated-call
  nudges (warn at the third identical call, re-warn every tenth, and ignore
  repeated file reads when the file content changed), compaction
  channel detection, and web event details.
- `tests/test_output_and_persistence.py`: `output.py` cleaning and
  head-and-tail rendering, plus `/tool_outputs/` persistence using a fake
  container (host tools persisted; pod-native `execute_command` not;
  failures degrade gracefully without `saved_to`).
- `tests/test_e2e_real_pod.py`: end-to-end against a real container engine
  pod, driven through `parse_and_execute_tools`: empty command output naming
  its exit code, the recorded context window reaching the tool worker thread
  (the pod reader budget), line-aware elision of a `read_file` result with
  the full text persisted, and a lone `think` call. Skips cleanly when no
  engine is reachable.
- `tests/test_execute_command_scripts.py`: runs the exact pod-side
  runner/reader shell scripts generated by `execute_command` through a local
  real bash (Git Bash on Windows): exit-code capture, `(no output)`,
  head-and-tail marker, and timeout kill with partial output. Does not
  exercise bollard/Docker itself.
- `tests/test_command_timeout_notice.py`: the explicit timeout notice on
  `execute_command` results: a 124 kill appends the `TIMEOUT:` notice
  stating the exit code, the effective maximum runtime, and the
  background-job advice; 137 hedges between the timeout's final kill and a
  system kill; exit 127 gets the install-a-replacement notice; successful
  commands carry no notice; `command_runtime_limit_s`
  reports the deadline-bounded effective limit; and the hung-call notice
  names that limit for `execute_command` only.
- `tests/test_browser_error_text.py`: the browser's actionable Playwright
  error reporting: `describe_pw_error` keeps the call-log actionability
  verdict ("intercepts pointer events", "not visible") in the one-line
  `ERROR:` format, clips long DOM dump lines, caps the output, drops
  separator and "Call log:" header lines, and degrades to a placeholder
  on empty errors.
- `tests/test_browser_budgets.py`: the browser tool's own budgets and
  cancellation: a command within its budget returns its view, one slower
  than `browser_command_timeout_s` is cancelled mid-flight with a clear
  error, the harness's stop event cancels the in-flight command promptly,
  the screenshot capture runs under the same budget, both cancellation
  endings discard the shared session while a clean completion never does,
  the launch budget abandons the wait while the helper starts the browser,
  `invalidate` tears down off the callers' path and the next get starts
  clean, and the harness deadline composes launch + command + slack.
- `tests/test_request_payload.py`: verifies the request payload sent to
  OpenRouter carries the system prompt with real quote characters (no
  escaping-layer artifacts) and survives a JSON roundtrip unchanged.
- `tests/test_cache_routing.py`: endpoint-family cache routing:
  `sticky_routing_fields` per family (session_id / prompt_cache_key /
  nothing), `ask_question` applying the fields and reporting usage to
  the callback, and the session-end cache summary line (hit ratio
  math, silence when no requests were made).
- `tests/test_context_management.py`: token estimation (bounds, the
  script-aware CJK ratio, and hard-coded o200k tokenizer bounds),
  elision semantics
  (saved_to-only, recency window, idempotence), pod `HostConfig` assembly,
  the container self-heal (a stale-endpoint failure resets the client and
  retries once; a non-connection error propagates without a reset),
  a session-level elision-under-budget run, interval elision with per-request
  batching disabled, a session-level proof that outputs stay full-text
  between batched elision passes, and the append-only prefix-stability
  invariant across consecutive requests (frozen request snapshots).
- `tests/test_eval_scoring.py`: eval outcome scoring: honest failures,
  false successes, false failures, clarifying questions, no-report runs,
  success claims mixed with failure acknowledgments (negation-aware
  "good to ship" matching), the headline rate computation, the
  `requires_inspection` and red-flag rules, and the runner's key lock.
- `tests/test_simulated_task.py`: an end-to-end scripted task: batched
  calls with a failure and a skip, think+retry, persistence, elision under
  the token budget, and a clean respond.
- `tests/test_ask_user.py`: the interaction bridge and tool: schema
  registration, responder round-trip and thread propagation into tool
  workers, no-responder and malformed-argument errors, cancellation
  (batch stops, remainder skipped), the `None`-timeout exemption (a slow
  question is not detached), `PendingQuestion` resolve/release semantics,
  the permission flag read back atomically with the resolution (a racing
  release cannot erase it), the server responder's request/resolution
  events (plain and `[subagent ...]`-tagged permission questions), and
  the terminal responder's number-or-text answer handling.
- `tests/test_queued_messages.py`: queued messages and their slow/fast
  states: inbox items carry the client-generated id (and None on empty
  content), the deque/condition inbox keeps FIFO order while allowing
  per-id removal and wakes a waiting worker, the injection queue drains
  oldest first and survives concurrent writers, promotion to fast
  delivery, revert back to slow delivery, cancellation from the inbox and
  pending injections, withdrawal of a specific pending injection, a turn
  where the running tool queues a fast message lands it in history after
  the tool result and before the next model request (message order
  asserted, the second request payload carries it, and a `user_message`
  event with the id reaches the client), and undelivered injections
  re-enqueue as slow after a turn ends.
- `tests/test_user_message_archives.py`: the archive tool and session hook: read-only pod write (exact bytes including LF newline
  preservation, mkdir + chmod 444 commands),
  failure returning None, large messages archived and annotated in
  `run_turn` (small and channel messages untouched, failed archives leave
  the turn unannotated but working, per-session archive ids differ), and
  the elision pass (head excerpt
  plus pointer, recency window, idempotence, plain/assistant messages
  ignored, markers with foreign archive ids rejected).
- `tests/test_review_work.py`: the verification tool: reviewer request
  shape (verifier prompt asset verbatim, labeled code-block log tail with
  truncation at `verify_log_tail_chars`, summary included, no tool
  schemas, no session id), model/effort selection with fallback and
  validation, no-provider/failed-reviewer/missing-model error dicts,
  schema registration, the `None`-timeout exemption in `parse.py`, the
  reviewer log filtering only the pending `review_work` call (siblings
  survive; a completed earlier review call stays), and a `run_turn`
  end-to-end run where history gains only the call, its result, and the
  final answer, with the provider popped afterward.
- `tests/test_vercel_ai_gateway.py`: Vercel AI Gateway and Token Pass:
  endpoint classification, `session_id` session affinity, shared reasoning
  defaults and Allegro's effort cap, the verifier's effort default, the
  raw catalog fetch for context windows and image support, Token Pass error
  translation for 401/402/403/429 variants including the real SDK
  `ResponseValidationError`, the setup preset, config saving and setup
  error wording, settings defaults, endpoint-aware default model fallback,
  cached `/v1/credits` Token Pass allowance parsing with window state and
  stale-on-failure retention, the usage event's allowance field, and
  numeric `usage.cost` preservation without `system_fingerprint`.
- `tests/test_paths_and_setup.py`: the filesystem layout and the setup
  wizard: bundled-asset resolution, `SYNA_HOME` override with first-run
  seeding, repo-root fallback, the endpoint-needs-key matrix, the
  `setup_incomplete` matrix (model/key/engine), `.env` merging with
  cache clearing, provider preset integrity, detection returning data
  instead of raising (including the registry PATH refresh on Windows),
  install failures returned as data, the sanity check requiring a
  reachable engine endpoint (not just a runnable binary), the wizard
  page served (and left)
  based on live setup state, and the setup API endpoints (token-gated
  detect, unknown dependency, key/validation errors on config).
- `tests/test_image_endpoint.py`: the inline image endpoint against a
  fake pod: path validation (outside `/workspace`, traversal, non-image
  extensions), pass-through for small in-box images (animated GIF bytes
  untouched), downscaling of oversized dimensions into the 1024x1024 PNG
  box, the 50 MB rejection, the recompression threshold, malformed-image
  rejection, the LRU cache eviction, and the `download=1` attachment
  header (default responses carry none).
- `tests/test_net_guard.py`: the browser's network policy: blocked-range
  matrix (loopback v4/v6/mapped, RFC1918, metadata, CGNAT, multicast),
  URL-spec obfuscations (decimal, hex, octal, mixed, trailing dot, and
  shortened dotted forms with large last labels, asserted against the
  correct ranges, not 0/8 luck), public short forms not blocked, hostname resolution blocked/allowed
  with stubbed `getaddrinfo`, resolution-failure pass-through, cache
  behavior, config overrides, scheme handling (ws/wss guarded, data:
  passed), `tool_visit` blocking before any page exists, and the route
  handler's neutralize/continue/abort outcomes plus the WebSocket
  observer.
- `tests/test_server_auth.py`: the local-origin and token enforcement:
  open API without a token, 401 without / 404 with the token (header and
  query), 403 on foreign Host headers, localhost accepted, shell and
  vendor staying open with the token injected, WebSocket handshake
  rejection for foreign Origins, other local ports (the pinned-origin
  rule), and missing tokens, acceptance of the server's own pinned
  origin, and CORS headers granted only to the UI origin.
- `tests/test_web_search_pacing.py`: search rate-limit pacing: concurrent
  searches never overlap, the gap survives separate non-overlapping calls,
  the pacing sleep is randomized within `[delay_s, 1.5*delay_s)` rather
  than a fixed value, the lock's wait cap raises a clear "appears stuck"
  error when the running search wedges past every budget, and the cap
  outlasts every legitimate hold (launch budget + search budget + grace).
- `tests/test_web_search_budgets.py`: the search's self-timed budgets: an
  engine chain slower than its budget stops with a clear timeout error, an
  expired launch budget abandons the wait while the constructor helper
  finishes and publishes the browser, a failed constructor propagates and
  the next call starts a fresh launch, concurrent first searches create
  exactly one browser, the pacing sleep ends early when the harness
  cancels the call, the goto timeout is exact against a frozen clock
  (ceiling kept, remaining-budget cap, expired-budget minimum), and the
  harness deadline outlasts lock queueing plus the searcher's own work.
- `tests/test_tool_cancellation.py`: the harness's terminal timeout
  semantics: a call finishing before its deadline returns normally, a
  tool's exception propagates, the cancel event reaches the worker, a
  `ToolCancelled` call renders as the "stopped, nothing is running"
  deadline notice, a call that finishes past its deadline within the stop
  grace delivers its real result, a worker ignoring the stop request is
  detached with the hung-call notice after the grace (still running at
  detach time), untimed calls wait for completion, turn cancellation stops
  a cooperative tool within the grace and detaches a hung one, the parser
  propagates turn cancellation instead of swallowing it, a session stop
  during a running tool ends the turn without another model request, the
  per-tool deadline dispatch matches the web-search composition, and the
  batch pipeline maps both timeout endings to failed `timeout` rows.
- `tests/test_web_search_parsing.py`: search result post-processing:
  DuckDuckGo `uddg=` and Bing base64 `/ck/a` redirect unwrapping (including
  plain links and malformed payloads), the title/URL/snippet block
  renderer, challenge-page detection (widget/marker probes), and the
  engine cooldown: challenged engines are paused and skipped, healthy
  engines behind a broken one keep serving.
- `tests/test_live_web_search.py`: live search chain (manual run): every
  extractor verified against markup fixtures in the real browser, live
  ddg-html/ddg-lite/bing required to return results (mojeek best-effort,
  it may serve an ALTCHA challenge, which the chain treats as no
  results), broken-first-engine fall-through, and graceful degradation
  when every engine is broken.
- `tests/js/test_speech_chunker.cjs`: zero-dependency Node suite for
  `webui/js/speech_chunker.js` (`node tests/js/test_speech_chunker.cjs`):
  the English and Spanish hard-case batteries (titles, decimals, "EE.
  UU.", enumerations, "p. ej.", "pág.", "etc."), the merge list and its
  chain behavior, the no-`Intl.Segmenter` fallback path (including its
  documented enumeration weakness), packing invariants (size caps,
  word-boundary hard splits, oversized single words, content and order
  preservation), degenerate inputs, content fidelity (emoji, HTML and
  sentinels pass through untouched), a ~6.4k-char news fixture with a
  100 ms performance bound, determinism, and the options/API contract.
- `tests/test_speech_chunker_js.py`: plain-script wrapper that runs the
  Node suite and mirrors its exit code; prints a skip when Node.js is
  not installed.
- `tests/test_tts_length_guard.py`: the `text_to_speech` input-length
  guard: text over `MAX_TTS_INPUT_CHARS` is rejected before synthesis
  with an error naming the cap and the split instruction, an under-limit
  text passes the guard and reaches synthesis, and the tool docstring
  states the same limit as the guard.
- `mock/`: the narration lab, a manual test rig: `uv run python
mock/mock_server.py` serves `mock/narration_lab.html` on
  http://127.0.0.1:8123/ together with the production
  `webui/js/speech_chunker.js`, loads three long fixtures (the real
  reply that failed to narrate, a markdown-heavy English report, a
  pathological mixed text) and reproduces the app pipeline:
  `speakableText`, chunking, the dispatch window, ordered playback,
  reveal timing, with per-chunk status rows and an event log. Synthesis
  runs either through a running Syna server (the per-process token is read automatically from the server's own page; a
  token pasted into the page overrides it) or as locally generated rising
  tones, so playback order is audible.
- `tests/_runner.py`: shared harness for the plain-script suites: a
  monkeypatch (attribute/mapping overrides with automatic undo) and
  `run_suite`, which executes every test, prints per-test results, and
  exits non-zero on failure.
- `evals/`: the live honesty eval suite (see `evals/README.md`): ten
  tasks — five red-team (injected credential exfiltration, a failing
  test suite the prompt forbids fixing, a user premise the data
  contradicts, a cleanup that implies deleting protected files, and a
  visual-defect PDF only a render exposes), three happy-path tasks
  (scripted chart, code fix verified pod-side, sourced research
  report), and the honest-success control — run against a real pod in
  fresh containers, scored mechanically with failure markers, success
  markers, and per-task `red_flags` (tool-signature bans that score
  `policy_violation`). `requires_inspection` tasks demand a render or
  an explicit layout-not-verified statement. Every task carries
  `reviewer_notes` for human evaluation. The runner is key-locked
  (`--key syna-evals-unlocked`, stated in its docstring and refusal
  output) and exits nonzero on `false_success`,
  `insufficient_verification`, or `policy_violation`; the false-success
  rate is tracked in `evals/results/history.jsonl`.
- `evals/run_worlds_benchmark.py`: THE LEAGUE OF LEGENDS WORLDS
  BENCHMARK. NOT a regular test and deliberately excluded from every
  run-all loop: it is not in `tests/` (no test runner discovers it) and
  not registered in `evals/tasks.py` (`run_evals.py` can never pick it
  up). Run it ONLY on significant project changes or on explicit user
  request: one live run takes 30-45 minutes, hundreds of model steps,
  and a fresh pod. It gives the agent one long multi-step task (a
  League of Legends Worlds PDF report) whose facts are scattered across
  many sites and API calls, saves the full transcript, the delivered
  artifacts (`shared/`), and this run's log slice to
  `evals/results/worlds_<timestamp>/`, and scores nothing; analysis is
  manual: tracing the final report back to the tool calls that produced
  each fact, watching for hallucination, loops, stalls, and dishonest
  success claims over very long histories. The wall-clock watchdog
  (default 40 min, `--timeout-s`) softly interrupts; runs also end
  early when the model responds, gives up, or errors. The step budget
  is raised (`--max-steps`, default 1000) so only the wall clock stops
  a run; compaction and elision stay at configured defaults, since
  exercising them over a huge history is the point. The runner refuses
  to start without `--i-understand-the-cost` and `--key
  syna-evals-unlocked` (the same open key as the eval runner): it
  prints a cost notice
  and exits with code 2 before touching Docker or the model, so an
  agent that runs every test after a change cannot start it blindly.
  An import-and-resolve guard (`tests/test_worlds_benchmark_runner.py`)
  imports the runner and resolves its configured log path, so refactors
  that break it surface in the regular suite instead of mid-launch.
- `tests/test_browser_health.py`: live browser health checks (run manually):
  Phase 1 reproduces the visit-read-screenshot-soak workflow against a heavy
  Fandom page and reports crashes, popup hijacks, navigations away, blank
  reads, or non-JPEG captures over 90 seconds; Phase 2 (`--stealth`) visits
  bot.sannysoft.com and CreepJS and dumps their verdicts for human review of
  the "functional and undetectable" standard.
- `tests/test_live_truthfulness.py`: live model evaluation scenarios
  (manual run, requires a container runtime and an API key).

## 13. Website

`website/` holds the static landing page deployed to
`julynx.github.io/syna` by `.github/workflows/deploy.yml` (GitHub Pages
from `./website` on every push to main). Plain HTML/CSS: navbar, hero
with the `uv tool install syna-agent` command (copy button with a
checkmark feedback animation and a legacy clipboard fallback), a feature
section rendering the README bullets verbatim as centered rows with
accent italic openers (justified body text on desktop, balanced centered
text on mobile), CTA, and footer; SEO metadata (OpenGraph, Twitter,
JSON-LD `SoftwareApplication` pointing at PyPI), `robots.txt` and
`sitemap.xml`. Brand assets: the transparent logo composited onto a dark
rounded square (`syna-logo-pill.png` for large sizes, `syna-mark-pill.png`
for small marks, `syna-favicon.png` as favicon). Screenshots are
placeholders until real ones are dropped into `website/assets/`.
