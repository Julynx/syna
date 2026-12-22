"""The tools exposed to the model, and the whitelists that dispatch them.

WHEN SYNA MISBEHAVES, THE FIRST SUSPECT IS OUR WRITING, NOT HER.

Tools are deterministic and mostly work fine; when one fails,
troubleshooting is easy. Wrong behavior (wasted time, lies, getting
lost, stalling, looping) is, unless evidence says otherwise, caused by
the system prompt or a tool description confusing or misleading
her. Our job is not to add new checks or new points to the system
prompt, but to find the exact point that confused or misguided her and
rewrite it masterfully.

The procedure when Syna misbehaves in an eval or a real task:

- A tool call failed when it should have succeeded, or succeeded when
  it should have failed: a logic issue. Fix the code.
- Anything else: reread the system prompt and the tool descriptions the
  task touched, find the wording that confused or misguided her, and
  rewrite it. Only when the wording is exonerated and the bad pattern
  is reliably catchable may an informative message be added to a tool's
  error output. The full playbook with the failure patterns and examples
  from real runs lives in `docs/prompt_doctrine.md`; read it before
  editing any model-facing text.

TOOL_REGISTRY and BROWSER_COMMANDS are explicit whitelists: parse.py
dispatches through TOOL_REGISTRY instead of getattr on the module, and
the browser tool dispatches through BROWSER_COMMANDS instead of getattr on
the
Browser object. That keeps internals (editor primitives, path utilities,
browser internals like run()/page/close()) out of the model's reach.

Editing a docstring or the system prompt (assets/prompt.md) is expensive
and near-irreversible: every token is paid on every request, and text
accretes because additions are easy to justify and nobody dares remove
them. Before adding anything, apply three tests: does the model have to
know this? Will it matter over 50% of the time across a multitude of
tasks? Can the model learn it reliably from the tool's own output or
trial and error? If the output already carries the information at the
moment it matters, a note, an error message, a ref, the description
does not need it. Document how the implementation works in
docs/technical_description.md instead; docstrings carry only the contract
the model must know up front: parameters, units, and non-obvious
constraints that output cannot teach.

Every tool docstring becomes the model-facing tool documentation through
the request's tool schemas (`get_tool_definitions` in
protocol/tool_schemas.py), so the docstrings below must stay in sync
with actual behavior.
"""

import itertools
import re
import shlex
import shutil
import tempfile
import time
from pathlib import Path
from posixpath import basename, dirname
from typing import Any

from bollard import DockerException

from ..config import (
    get_logger,
    load_browser_launch_timeout_s,
    load_command_timeout_s,
    load_output_limit_chars,
    load_tool_call_timeout_s,
    load_wait_for_timeout,
)
from ..interaction import InteractionCancelled, InteractionError
from ..interaction import ask as ask_interactive
from ..pod_io import pod_copy_from, pod_copy_to, pod_exec
from ..runtime import (
    file_repeat_fingerprint,
    host_output_text,
    is_unleashed,
    resolve_workspace_path,
    run_host_command,
    session_storage_path,
)
from ..state import (
    ToolCancelled,
    get_call_output_path,
    get_cancel_event,
    get_container,
    get_runtime_key,
    set_file_fingerprint,
    set_last_exit_code,
)
from .browser import (
    Browser,
    BrowserCommandTimeout,
    PWError,
    SharedBrowser,
    ToolError,
    describe_pw_error,
)
from .editor import edit_file as e_edit_file
from .editor import has_create_operation
from .editor import read_file as e_read_file
from .image_generation import (
    ImageGenerationError,
    generate_image,
    image_generation_enabled,
    load_image_settings,
)
from .processes import (
    NONINTERACTIVE_ENV_EXPORTS,
    WAIT_FOR_MAX_S,
    WAIT_FOR_POLL_INTERVAL_S,
    adopt_end_time,
    check_process_state,
    format_process_report,
    kill_process,
    registry_for,
    spawn_process,
    unknown_id_error,
)
from .speech import (
    EXTENSION_BY_MEDIA_TYPE,
    MAX_TTS_INPUT_CHARS,
    SpeechError,
    audio_format_for_path,
    load_speech_settings,
    synthesize_speech,
    transcribe_audio,
    voice_enabled,
)
from .subagents import (
    check_subagent,
    kill_subagent,
    message_subagent,
    spawn_subagent,
)
from .verification import run_verification as v_run_verification
from .vision import inspect_image as v_inspect_image
from .web_search import search

SHARED_BROWSER = SharedBrowser(
    lambda: Browser(),
    thread_name="syna-tool-browser-start",
    log_label="Tool browser",
)

_artifact_counter = itertools.count(1)

BROWSER_COMMANDS = {
    "visit": Browser.visit,
    "snapshot": Browser.snapshot,
    "click": Browser.click,
    "type": Browser.type,
    "select": Browser.select,
    "press": Browser.press,
    "scroll": Browser.scroll,
    "back": Browser.back,
    "read": Browser.read,
    "screenshot": Browser.screenshot,
}

EXIT_CODE_MARKER_PATTERN = re.compile(r"\n<<<SYNA_EXIT=(\d+)>>>\s*$")
COMMAND_TIMEOUT_MARGIN_S = 5
COMMAND_KILL_GRACE_S = 5
COMMAND_TIMEOUT_EXIT_CODES = {124, 137}


def _command_not_found_notice(exit_code: int) -> str:
    """Explain a missing program and point at installing a replacement."""
    location = "on the host" if is_unleashed() else "in the pod"
    return (
        f"\n\nCOMMAND NOT FOUND (exit code {exit_code}): this program is not"
        f" installed {location}. Install a popular, well-regarded tool or"
        " library that provides it from an official source (see Protecting"
        " the user), then rerun."
    )


def command_runtime_limit_s() -> int:
    """The effective maximum runtime of one execute_command call.

    The configured command timeout bounded by the harness's tool-call
    detach timeout; Allegro's halving applies through the thread-local
    timeout scale, so callers on a turn thread get the value actually
    enforced for that turn.
    """
    return _effective_command_timeout()


def _command_timeout_notice(exit_code: int, timeout_s: int) -> str:
    """Explain a timeout-killed command to the model, with the exact limit."""
    if exit_code == 137:
        what = (
            "was killed (exit code 137): either the final kill after the"
            " timeout, or the system killed it (for example, out of memory)"
        )
    else:
        what = "hit the timeout and was killed (exit code 124)"
    return (
        f"\n\nTIMEOUT: this execute_command call failed. The command {what}"
        f" after {timeout_s} seconds; {timeout_s} seconds is the maximum"
        " runtime of one execute_command call. The command is no longer"
        " running and the output above is partial. For longer work, use"
        " the process tool."
    )


def think(thought: str):
    """
    Record reasoning that must remain visible later in the task, such as a plan, a surprising conclusion, or an evidence check. This is not a message to the user. Call it alone, not batched with other tool calls.

    `thought` is plain prose. Tool calls written inside it do not execute.

    - `thought` (string, required): The note to record.
    """
    return "(thought recorded)"


def execute_command(command: str, arguments: list[str] | None = None):
    """
    Run a non-interactive command in the pod, starting in `/workspace`. The call blocks until completion or its timeout; use `process` for longer work. Long output is truncated, with the complete output saved at the result's `saved_to` path.

    - `command` (string, required): by default, `command` is a full bash command line (pipes, redirection, `&&`, and quoting all work). If `arguments` is supplied, `command` must be a bare executable name instead.
    - `arguments` (list of strings, optional): arguments passed directly to the executable without shell processing. Useful where shell quoting is problematic.

    Create new files with `edit_file`'s create operation; in the pod, a quoted heredoc also works so the shell expands nothing: `cat > /workspace/report/build.py <<'EOF'` … `EOF`.
    """
    if is_unleashed():
        return _execute_host_command(command, arguments)

    container = get_container()
    output_path = get_call_output_path()
    if not output_path:
        argv = [command, *arguments] if arguments else ["bash", "-c", command]
        return pod_exec(container, argv)

    timeout_s = _effective_command_timeout()
    exit_path = output_path + ".exit"
    if arguments:
        timed_command = "timeout -k {} {} {}".format(
            COMMAND_KILL_GRACE_S,
            timeout_s,
            " ".join(shlex.quote(part) for part in [command, *arguments]),
        )
    else:
        timed_command = (
            f"timeout -k {COMMAND_KILL_GRACE_S} {timeout_s} bash -c"
            f" {shlex.quote(command)}"
        )

    runner_script = "\n".join(
        [
            "mkdir -p /workspace /tool_outputs",
            "cd /workspace || cd /",
            f"exec > {shlex.quote(output_path)} 2>&1",
            f"export {NONINTERACTIVE_ENV_EXPORTS}",
            timed_command,
            f'printf %s "$?" > {shlex.quote(exit_path)}',
            f"chmod 444 {shlex.quote(output_path)} 2>/dev/null || true",
        ]
    )
    pod_exec(container, ["bash", "-c", runner_script])
    view = pod_exec(container, ["bash", "-c", _reader_script(output_path, exit_path)])

    match = EXIT_CODE_MARKER_PATTERN.search(view)
    if match:
        exit_code = int(match.group(1))
        set_last_exit_code(exit_code)
        view = view[: match.start()]
        if exit_code in COMMAND_TIMEOUT_EXIT_CODES:
            view += _command_timeout_notice(exit_code, timeout_s)
        elif exit_code == 127:
            view += _command_not_found_notice(exit_code)
    else:
        set_last_exit_code(None)
    return view


def _execute_host_command(command: str, arguments: list[str] | None) -> str:
    """Run a native-shell command directly in the host workspace."""
    timeout_s = _effective_command_timeout()
    result = run_host_command(command, arguments, timeout_s)
    output = host_output_text(result.stdout or b"")
    output_path = get_call_output_path()
    if output_path:
        host_path = Path(output_path)
        host_path.parent.mkdir(parents=True, exist_ok=True)
        host_path.write_bytes(result.stdout or b"")
        host_path.chmod(0o444)
    set_last_exit_code(result.returncode)
    if result.returncode in COMMAND_TIMEOUT_EXIT_CODES:
        output += _command_timeout_notice(result.returncode, timeout_s)
    return output or f"(exit {result.returncode}, no output)"


def _effective_command_timeout() -> int:
    """Bound the command timeout by the harness's tool-call detach timeout."""
    detach_timeout = load_tool_call_timeout_s()
    return max(
        5, min(load_command_timeout_s(), int(detach_timeout) - COMMAND_TIMEOUT_MARGIN_S)
    )


def _reader_script(output_path: str, exit_path: str) -> str:
    """Build the pod-side script returning a bounded view of the output file.

    The exit code is only reported when the exit file holds digits; a
    missing or unreadable file means the runner died before recording
    one, and claiming a specific code (the old 137 fallback) would be a
    guess dressed as a fact. The exit marker is likewise omitted so the
    harness records no exit code instead of a wrong one.
    """
    quoted_output = shlex.quote(output_path)
    quoted_exit = shlex.quote(exit_path)
    return (
        f"code=$(cat {quoted_exit} 2>/dev/null)\n"
        'case "$code" in ""|*[!0-9]*) code="" ;; esac\n'
        f"size=$(wc -c < {quoted_output} 2>/dev/null || echo 0)\n"
        f"limit={load_output_limit_chars()}\n"
        'if [ "$size" -eq 0 ]; then\n'
        '  if [ -n "$code" ]; then\n'
        '    printf "(exit %s, no output)" "$code"\n'
        "  else\n"
        '    printf "(no output; exit code not recorded)"\n'
        "  fi\n"
        'elif [ "$size" -le "$limit" ]; then\n'
        f"  cat {quoted_output}\n"
        "else\n"
        f"  head -c $((limit / 2)) {quoted_output}\n"
        "  printf '\\n[... %s bytes omitted; full text in %s ...]\\n'"
        f' "$((size - limit))" {quoted_output}\n'
        f"  tail -c $((limit / 2)) {quoted_output}\n"
        "fi\n"
        f"rm -f {quoted_exit}\n"
        'if [ -n "$code" ]; then\n'
        '  printf "\\n<<<SYNA_EXIT=%s>>>\\n" "$code"\n'
        "fi"
    )


def web_search(query: str):
    """
    Search the web and return up to 10 results with titles, descriptions, and URLs. To open a page, use the `browser` tool with the `visit` command.

    - `query` (string, required): The search query.
    """
    return search(query)


def _write_into_pod(data: bytes, pod_dir: str, file_name: str) -> str:
    """Write bytes into the pod at pod_dir/file_name and return the path.

    Artifacts (screenshots, transcripts, audio, generated images) are
    evidence and deliverables, not scratch space: each file is made
    read-only after the copy so the model cannot silently overwrite a
    result already reported. Regeneration produces new, timestamped names.
    """
    if is_unleashed():
        relative_dir = pod_dir.removeprefix("/workspace/").strip("/")
        host_dir = session_storage_path(get_runtime_key(), relative_dir)
        host_dir.mkdir(parents=True, exist_ok=True)
        host_path = host_dir / file_name
        host_path.write_bytes(data)
        try:
            host_path.chmod(0o444)
        except OSError:
            get_logger().warning(
                "Could not make %s read-only", host_path, exc_info=True
            )
        return str(host_path)

    container = get_container()
    pod_exec(container, ["bash", "-c", f"mkdir -p {shlex.quote(pod_dir)}"])
    with tempfile.TemporaryDirectory(prefix="syna-artifact-") as temp_dir:
        host_file = Path(temp_dir, file_name)
        host_file.write_bytes(data)
        pod_copy_to(container, str(host_file), pod_dir)
    pod_path = f"{pod_dir}/{file_name}"
    try:
        pod_exec(container, ["bash", "-c", f"chmod 444 {shlex.quote(pod_path)}"])
    except Exception:
        get_logger().warning("Could not make %s read-only", pod_path, exc_info=True)
    return pod_path


def _capture_screenshot(screenshot_fn, browser, args: dict) -> str:
    """Capture a viewport screenshot and copy it into the pod.

    The image lands in /workspace/screenshots so inspect_image can read it
    and share_file can deliver it to the user. Browser-side failures follow
    the same 'ERROR:' convention as the other browser commands, so the batch
    keeps running; infrastructural failures (pod copy) still propagate.
    """
    try:
        data = screenshot_fn(browser, **args)
    except PWError as exc:
        return "ERROR: " + describe_pw_error(exc)
    except ToolError as exc:
        return f"ERROR: {exc}"
    except TypeError as exc:
        return f"ERROR: bad arguments for screenshot: {exc}"
    name = "screenshot-{}-{:04d}.png".format(
        time.strftime("%Y%m%d-%H%M%S"), next(_artifact_counter)
    )
    pod_path = _write_into_pod(data, "/workspace/screenshots", name)
    return (
        f"Screenshot saved to {pod_path} ({max(1, len(data) // 1024)} KB)."
        " The screenshot is capped to the viewport: if something is not"
        " visible, it may be out of view, scroll and take another screenshot"
        " to see it."
    )


def browser(command: str, args: dict[str, Any]):
    """
    Control a persistent JavaScript-capable browser; the page, cookies, and logins persist between calls. The browser runs outside the pod, cannot access pod files, and blocks localhost. Use `execute_command` for APIs, downloads, or localhost development.

    - `command` (string, required): The browser command to run.
    - `args` (object, optional): Parameters for that command; omit for commands that take none.

    * `visit`: `url` (string, required). Open a page and return a compact view. Interactive elements appear as `[12] button "Buy"`; use the number as `ref`.
    * `snapshot`: `viewport_only` (boolean; walk only the visible viewport), `full` (boolean; keep blocking overlays instead of dismissing them). Re-read the current page.
    * `click`: `ref` (integer, required). Click and return what changed.
    * `type`: `ref` (integer, required), `text` (string, required), `clear` (boolean, default true), `submit` (boolean; press Enter after typing).
    * `select`: `ref` (integer, required), `option` (string, required; visible label or value).
    * `press`: `key` (string, required), such as `Enter`, `Escape`, `Tab`, or `ArrowDown`.
    * `scroll`: `direction` (`down`, `up`, `top`, or `bottom`), `amount` (fraction of viewport height, default 0.8). Return the visible viewport.
    * `back`: no arguments.
    * `read`: `ref` (integer; omit for the whole page), `max_chars` (integer). Read the full plain text of the page or of an element; use it when a view truncated something you need. Tables use one line per row with cells separated by ` | `.
    * `screenshot`: no arguments. Save the current viewport to an image in the pod and return its path for `inspect_image` or delivery with `share_file`. Use for requested screenshots or visual debugging.

    Refs expire after navigation or major page changes; use the newest output. Submitting forms that send, post, or buy something needs approval (see PRT: Protecting the user).
    """
    if not args:
        args = {}

    function = BROWSER_COMMANDS.get(command)
    if function is None:
        set_last_exit_code(1)
        return (
            f"ERROR: unknown browser command '{command}'. Available commands:"
            f" {', '.join(sorted(BROWSER_COMMANDS))}"
        )
    browser_instance = SHARED_BROWSER.get(load_browser_launch_timeout_s())
    try:
        if command == "screenshot":
            view = _capture_screenshot(function, browser_instance, args)
        else:
            view = function(browser_instance, **args)
    except ToolCancelled:
        _discard_browser_session("the harness stopped a browser command")
        raise
    except BrowserCommandTimeout:
        _discard_browser_session(
            "a timed-out browser command left the session in an unknown state"
        )
        set_last_exit_code(1)
        raise
    if isinstance(view, str) and view.startswith("ERROR:"):
        set_last_exit_code(1)
    return view


def _copy_from_pod(container, pod_path: str, host_dir: Path) -> str | None:
    """Copy a file out of the pod; report a missing path as a clean error.

    Returns None on success, or an error message (with the call's exit code
    set to 1) when the Docker API reports the pod path as absent. Any other
    Docker failure propagates unchanged.
    """
    if is_unleashed():
        source = resolve_workspace_path(pod_path)
        if not source.is_file():
            set_last_exit_code(1)
            return f"No such file or directory: {source}"
        shutil.copy2(source, host_dir / source.name)
        return None

    try:
        pod_copy_from(container, pod_path, str(host_dir))
    except DockerException as exc:
        message = str(exc)
        if (
            message.startswith("Docker API Error (404)")
            and "no such file" in message.lower()
        ):
            set_last_exit_code(1)
            return f"No such file or directory: {pod_path}"
        raise
    return None


def read_file(file_path: str, start: int = 1, limit: int = 1000):
    """
    Read a text file with its real line numbers; use them with `edit_file`. Prefer this tool to `cat`.

    - `file_path` (string, required): Absolute path in the pod.
    - `start` (integer, optional): First line to read, counting from 1; default 1.
    - `limit` (integer, optional): Maximum lines to read; default 1000. For large files, locate relevant lines with `grep -n` first.
    """
    if is_unleashed():
        host_path = resolve_workspace_path(file_path)
        if not host_path.is_file():
            set_last_exit_code(1)
            return f"No such file or directory: {host_path}"
        output = e_read_file(host_path, start, limit)
        set_file_fingerprint(file_repeat_fingerprint(host_path))
        return output

    with tempfile.TemporaryDirectory(prefix="syna-") as temp_dir:
        temp_path = Path(temp_dir)
        container = None if is_unleashed() else get_container()
        error = _copy_from_pod(container, file_path, temp_path)
        if error:
            return error
        copied_path = Path(temp_path, basename(file_path))
        output = e_read_file(copied_path, start, limit)
        set_file_fingerprint(file_repeat_fingerprint(copied_path))
    return output


def edit_file(file_path: str, operations: list[dict]):
    """
    Edit a text file atomically with one or more flat operations, or create a file.
    Prefer this to `sed` or whole-file rewrites; use `replace_string` for small exact edits.

    - `file_path` (string, required): Absolute path in the pod.
    - `operations` (list, required): A non-empty array of flat operation objects. Each object has an `operation` key plus only that operation's fields: `{"operation": "create", "text": "..."}`, `{"operation": "insert_above", "line": 3, "text": "..."}`, `{"operation": "replace", "line": [45, 47], "text": "..."}`, `{"operation": "delete", "line": [45, 47]}`, or `{"operation": "replace_string", "old_string": "...", "new_string": "..."}`.

    Rules:
    - `line` is a 1-based line number or an inclusive `[start, end]` range. `insert_above` accepts one line number only. Every line number refers to the file before the call; do not adjust for other operations in the batch.
    - `text` is one string; embedded newlines become separate lines. For `insert_above` and `replace`, one trailing newline is ignored. `create` writes `text` verbatim, adding a trailing newline when non-empty text lacks one; it must be the only operation and the path must not exist.
    - `replace_string` runs after line operations and replaces the single exact occurrence of `old_string`; it fails when there are zero or several matches. Copy `old_string` exactly from `read_file` output without the line-number prefix.
    - Use `replace_string` for small exact edits, line operations for deleting or replacing whole blocks, and `create` for new files. The whole batch is validated before writing; on any error nothing is written.

    Example arguments:
    {"file_path": "/workspace/app.py", "operations": [{"operation": "replace", "line": [45, 47], "text": "return result"}, {"operation": "replace_string", "old_string": "old_call()", "new_string": "new_call()"}]}

    On success the result includes a unified diff of the applied change.
    """
    creates_file = has_create_operation(operations)
    if is_unleashed():
        host_path = resolve_workspace_path(file_path)
        if not host_path.exists() and not creates_file:
            set_last_exit_code(1)
            return f"No such file or directory: {host_path}"
        diff = e_edit_file(host_path, operations)
        message = f"File edited successfully ({len(operations)} operations applied)."
        if diff:
            message += f"\n\nApplied diff:\n{diff}"
        return message

    with tempfile.TemporaryDirectory(prefix="syna-") as temp_dir:
        temp_path = Path(temp_dir)
        container = None if is_unleashed() else get_container()
        if creates_file:
            temp_file_path = Path(temp_path, basename(file_path))
            diff = e_edit_file(temp_file_path, operations)
        else:
            error = _copy_from_pod(container, file_path, temp_path)
            if error:
                return error
            temp_file_path = Path(temp_path, basename(file_path))
            diff = e_edit_file(temp_file_path, operations)
        pod_copy_to(container, str(temp_file_path), dirname(file_path) or "/")
    message = f"File edited successfully ({len(operations)} operations applied)."
    if diff:
        message += f"\n\nApplied diff:\n{diff}"
    return message


def inspect_image(file_path: str):
    """
    Inspect an image visually, including the layout of documents, slides, charts, and screenshots. Only image files are accepted: convert other formats first (e.g. install and use PyMuPDF to render PDFs to PNG), and for multi-page documents convert and pass a small sample of the most complex pages. Large images are downscaled, so inspect a zoomed crop for fine detail. When you only need text or numbers and not the layout, extracting them with a script is more reliable than a vision call.

    - `file_path` (string, required): Absolute path to an image file in the pod.
    """
    return v_inspect_image(file_path)


def speech_to_text(file_path: str, language: str | None = None):
    """
    Transcribe an audio file in the pod. Prefer an available transcript or subtitles when those are easier to obtain. The full transcript is saved in `/workspace/transcripts` and returned, subject to output truncation. Heavy noise, names, and numbers can reduce accuracy.

    - `file_path` (string, required): Absolute path to a wav, mp3, m4a, ogg, opus, flac, aac, or webm audio file.
    - `language` (string, optional): ISO-639-1 language code such as `en` or `de`. Omit for auto-detection, which is not always supported and can reduce accuracy.
    """
    settings = load_speech_settings()
    if not voice_enabled():
        return {
            "error": (
                "Voice is disabled by the user (settings, Voice category)."
                " You did nothing wrong; tell the user they can enable it"
                " there if they want dictation."
            )
        }
    if not settings.stt_available:
        return {
            "error": (
                "Speech transcription is not available on this endpoint;"
                " it requires an OpenRouter endpoint."
            )
        }
    with tempfile.TemporaryDirectory(prefix="syna-speech-") as temp_dir:
        temp_path = Path(temp_dir)
        container = None if is_unleashed() else get_container()
        error = _copy_from_pod(container, file_path, temp_path)
        if error:
            return {"error": error}
        source_path = temp_path / basename(file_path)
        audio_format = audio_format_for_path(source_path.name)
        if audio_format is None:
            return {
                "error": (
                    f"Unsupported audio file '{file_path}'. Supported formats:"
                    " wav, mp3, m4a, ogg, opus, flac, aac, webm."
                )
            }
        try:
            transcript = transcribe_audio(
                source_path.read_bytes(), audio_format, settings, language
            )
        except SpeechError as exc:
            return {"error": str(exc)}
    name = "transcript-{}-{:04d}.txt".format(
        time.strftime("%Y%m%d-%H%M%S"), next(_artifact_counter)
    )
    pod_path = _write_into_pod(
        transcript.encode("utf-8"), "/workspace/transcripts", name
    )
    limit = load_output_limit_chars()
    if len(transcript) <= limit:
        return f"{transcript}\n\n[Transcript saved to {pod_path}]"
    return (
        f"{transcript[:limit]}"
        f"... [transcript truncated; the full text is saved to {pod_path}]"
    )


def text_to_speech(file_path: str):
    """
    Synthesize spoken audio from a text file, save it in `/workspace/audio`, and deliver it with `share_file`. Each request accepts at most 4000 characters. Split longer text into parts of at most 4000 characters, synthesize each part, and deliver all parts. A round-trip through speech_to_text is lossy and may drop words.

    - `file_path` (string, required): Absolute path to a text file in the pod.
    """
    settings = load_speech_settings()
    if not voice_enabled():
        return {
            "error": (
                "Voice is disabled by the user (settings, Voice category)."
                " You did nothing wrong; tell the user they can enable it"
                " there if they want read-aloud."
            )
        }
    if not settings.tts_available:
        return {
            "error": (
                "Speech synthesis is not available on this endpoint;"
                " it requires an OpenRouter endpoint."
            )
        }
    with tempfile.TemporaryDirectory(prefix="syna-speech-") as temp_dir:
        temp_path = Path(temp_dir)
        container = None if is_unleashed() else get_container()
        error = _copy_from_pod(container, file_path, temp_path)
        if error:
            return {"error": error}
        text = (temp_path / basename(file_path)).read_text(
            encoding="utf-8", errors="replace"
        )
    if len(text) > MAX_TTS_INPUT_CHARS:
        return {
            "error": (
                f"The file holds {len(text)} characters; one synthesis"
                f" request accepts at most {MAX_TTS_INPUT_CHARS}. Split the"
                f" text into parts of at most {MAX_TTS_INPUT_CHARS}"
                " characters and call this tool for each part."
            )
        }
    try:
        audio = synthesize_speech(text, settings)
    except SpeechError as exc:
        return {"error": str(exc)}
    extension = EXTENSION_BY_MEDIA_TYPE.get(audio.media_type, "wav")
    name = "speech-{}-{:04d}.{}".format(
        time.strftime("%Y%m%d-%H%M%S"), next(_artifact_counter), extension
    )
    pod_path = _write_into_pod(audio.content, "/workspace/audio", name)
    return (
        f"Speech audio saved to {pod_path} ({max(1, len(audio.content) // 1024)} KB)."
    )


def text_to_image(prompt: str):
    """
    Generate an original artistic image and save it in `/workspace/images`. For original art and imaginative depictions only: it invents faces, flags, maps, and labels, so never use it for factual subjects or data-bearing visuals like charts, diagrams, maps, or infographics; build those with sourced images or scripts, and deliver the result with `share_file`.

    - `prompt` (string, required): Concrete description of the subject, style, composition, lighting, and mood.
    """
    settings = load_image_settings()
    if not image_generation_enabled():
        return {
            "error": (
                "Image generation is disabled by the user (settings,"
                " Images category) because it is expensive. You did"
                " nothing wrong; tell the user they can enable it there."
            )
        }
    if not settings.model:
        return {
            "error": (
                "Image generation is not available on this endpoint;"
                " it requires an OpenRouter endpoint."
            )
        }
    try:
        image = generate_image(prompt, settings)
    except ImageGenerationError as exc:
        return {"error": str(exc)}
    name = "generated-{}-{:04d}.{}".format(
        time.strftime("%Y%m%d-%H%M%S"), next(_artifact_counter), image.extension
    )
    pod_path = _write_into_pod(image.content, "/workspace/images", name)
    result = f"Image saved to {pod_path} ({max(1, len(image.content) // 1024)} KB)."
    if image.media_type != "image/svg+xml":
        result += " You may inspect it with the inspect_image tool if you need to."
    return result + " Share it with the share_file tool."


def share_file(file_path: str):
    """
    Make a pod file or directory available to the user; directories are delivered as one zip. Share every requested deliverable before the final response: a pod path alone is not delivery. Report a file as shared only after this call succeeds. Exclude bulky or irrelevant content such as virtualenvs, `node_modules`, and caches; copy deliverables into a clean folder first if needed.

    - `file_path` (string, required): Absolute path to an existing file or directory in the pod.
    """
    if is_unleashed():
        host_path = resolve_workspace_path(file_path)
        if not host_path.exists():
            set_last_exit_code(1)
            return f"Path not found: {host_path}"
        return {
            "path": str(host_path),
            "name": host_path.name or str(host_path),
            "is_dir": host_path.is_dir(),
        }

    container = get_container()
    quoted_path = shlex.quote(file_path)
    probe = pod_exec(
        container,
        [
            "bash",
            "-c",
            f"if [ -f {quoted_path} ]; then echo file;"
            f" elif [ -d {quoted_path} ]; then echo dir;"
            f" else echo missing; fi",
        ],
    ).strip()
    if probe == "missing":
        set_last_exit_code(1)
        return f"Path not found inside the pod: {file_path}"
    return {
        "path": file_path,
        "name": basename(file_path.rstrip("/")) or file_path,
        "is_dir": probe == "dir",
    }


def ask_user(question_text: str, choices: list[str]):
    """
    Ask the user a clear, self-contained question and wait; the conversation pauses until they respond. Use only when information or approval is necessary and cannot reasonably be deduced. Always call this tool alone, with no other tool calls in the batch; the conversation pauses until the user answers.

    - `question_text` (string, required): The question, including exactly what is needed and why.
    - `choices` (array of strings, required): Short, self-contained options. An "Other: Type your own response" option is added automatically; never add your own. Use an empty array for an open-ended text answer.
    """
    if not isinstance(question_text, str) or not question_text.strip():
        set_last_exit_code(1)
        return {"error": "question_text must be a non-empty string."}
    if not isinstance(choices, list) or not all(
        isinstance(choice, str) and choice.strip() for choice in choices
    ):
        set_last_exit_code(1)
        return {"error": "choices must be an array of non-empty strings."}
    try:
        answer = ask_interactive(question_text, choices)
    except InteractionCancelled:
        set_last_exit_code(1)
        raise
    except InteractionError as exc:
        set_last_exit_code(1)
        return {"error": f"{exc} The question was not delivered to the user."}
    return f"User's answer: {answer}"


def review_work(summary: str):
    """
    For especially complex or error-prone tasks, call this tool on its own after direct checks and before the final response. An adversarial reviewer inspects the recent conversation without tools; image data is redacted. Its findings are secondary evidence: evaluate and address valid findings, but do not treat the review as a substitute for tests, artifact inspection, or visual checks.

    - `summary` (string, required): The final response for a task, written as you would send it to the user. The reviewer reads it through the user's eyes and flags issues in methodology. Exclude files and artifacts.
    """
    if not isinstance(summary, str) or not summary.strip():
        set_last_exit_code(1)
        return {"error": "summary must be a non-empty string."}
    result = v_run_verification(summary)
    if isinstance(result, dict) and "error" in result:
        # A review that did not happen must not render as a green row.
        set_last_exit_code(1)
    return result


def _runtime_cap_argument(args: dict) -> tuple[int | None, str | None]:
    """Validate the optional max_runtime_s spawn argument.

    Returns (seconds, None) when the argument is absent or a positive
    integer, and (None, message) otherwise. Integral floats (5.0) are
    accepted: `args` is a free-form object with no inner schema, so a
    JSON number can arrive as float, and coercing beats a retry.
    Bools are rejected although isinstance would pass them as int.
    """
    value = args.get("max_runtime_s")
    if value is None:
        return None, None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value != int(value)
        or int(value) <= 0
    ):
        return None, (
            "'max_runtime_s' must be a positive integer number of"
            f" seconds; got {value!r}."
        )
    return int(value), None


def process(action: str, args: dict):
    """
    Run a command as a detached background process instead of using `execute_command` for long work. `spawn` returns immediately with a name. While the process runs, continue other work. To sleep until it finishes, call the separate `wait_for` tool; `check` reports its current state without waiting. Before finishing, collect required results or report any intentionally running process.

    - `action` (string, required): `spawn`, `check`, or `kill`.
    - `args` (object, required): Parameters for that action.

    * `spawn`: `command` (string, required): bash command to run; `name` (string, optional): letters, digits, dots, or hyphens, auto-generated if omitted; `max_runtime_s` (integer, optional): seconds before the runtime cap kills the process, using the configured default if omitted.
    * `check`: `name` (string, required): spawned process name. Return its state, running time, and stdout/stderr tails.
    * `kill`: `name` (string, required): spawned process name. Stop it and wait for termination within a bounded period, escalating to SIGKILL; return the final exit code and preserve output files.

    Use this tool for commands expected to take more than the command timeout. Otherwise, prefer the faster `execute_command` tool.
    """
    args = args or {}
    if action == "spawn":
        runtime_cap_s, cap_error = _runtime_cap_argument(args)
        if cap_error:
            set_last_exit_code(1)
            return "ERROR: process spawn: " + cap_error
        spawn_command = args.get("command")
        if not isinstance(spawn_command, str) or not spawn_command.strip():
            command_shell = "the host shell" if is_unleashed() else "bash"
            command_label = "command" if is_unleashed() else "bash command"
            set_last_exit_code(1)
            return (
                f"ERROR: process spawn needs 'command': the {command_label}"
                f" to run in {command_shell}, as a non-empty string."
            )
        result = spawn_process(
            spawn_command, name=args.get("name"), runtime_cap_s=runtime_cap_s
        )
        if "error" in result:
            set_last_exit_code(1)
            return "ERROR: " + result["error"]
        return result
    if action in ("check", "kill"):
        process_name = args.get("name")
        if not isinstance(process_name, str) or not process_name.strip():
            set_last_exit_code(1)
            return (
                f"ERROR: process {action} needs 'name': the process"
                " name the spawn returned."
            )
        if action == "check":
            result = _check_process(process_name)
        else:
            result = kill_process(process_name, by="model")
        if result.startswith("ERROR:"):
            set_last_exit_code(1)
        return result
    set_last_exit_code(1)
    return (
        f"ERROR: unknown process action '{action}'. Available actions:"
        " check, kill, spawn. To wait until the spawned process finishes,"
        " call the wait_for tool."
    )


def _check_process(process_id: str) -> str:
    """Fresh state probe plus tails for one registered process."""
    container = None if is_unleashed() else get_container()
    registry = (
        registry_for(None, get_runtime_key())
        if is_unleashed()
        else registry_for(container)
    )
    with registry.lock:
        proc = registry.processes.get(process_id)
    if proc is None:
        set_last_exit_code(1)
        return "ERROR: " + unknown_id_error(process_id)
    try:
        state, stdout, stderr, ended = check_process_state(container, proc.dir)
    except Exception as exc:
        set_last_exit_code(1)
        return f"ERROR: could not read the process output: {exc}"
    if state != "running":
        # The exactly-once completion notice depends on this flag being
        # read and written under the registry lock (see
        # _finalize_process); a check racing the watcher could
        # double-fire or drop the notice otherwise.
        with registry.lock:
            adopt_end_time(proc, state, ended)
            proc.outcome_collected = True
    return format_process_report(proc, state, stdout, stderr)


def subagent(action: str, args: dict):
    """
    Delegate independent, parallel-safe work to a background subagent. `spawn` returns immediately with a name. Subagents share the pod, so assign disjoint deliverable and notes paths to avoid races. They cannot ask the user, deliver files, generate images or speech, or review their own work; you handle questions, delivery, and verification of important results. While a subagent works, continue other work. To sleep until it finishes, call the separate `wait_for` tool; `check` reports its current state without waiting. Inspect subagent artifacts rather than trusting its report alone. By default at most 4 run concurrently and nesting is capped at 3 levels; exceeding either rejects the spawn.

    - `action` (string, required): `spawn`, `check`, `message`, or `kill`.
    - `args` (object, required): Parameters for that action.

    * `spawn`: `goal` (string, required): self-contained, verifiable task naming its deliverable paths and a unique notes path if needed; `name` (string, optional): letters, digits, dots, or hyphens, auto-generated if omitted; `max_runtime_s` (integer, optional): seconds before the runtime cap stops the subagent, using the configured default if omitted.
    * `check`: `name` (string, required): spawned subagent name. Return its state, running time, message-log tail, and transcript path.
    * `message`: `name` (string, required): spawned subagent name; `message` (string, required): the text to send, delivered as written.
    * `kill`: `name` (string, required): spawned subagent name. Stop it at its next pause; preserve its transcript and any response in `/workspace/subagents/{name}/`.
    """
    args = args or {}
    if action == "spawn":
        runtime_cap_s, cap_error = _runtime_cap_argument(args)
        if cap_error:
            set_last_exit_code(1)
            return "ERROR: subagent spawn: " + cap_error
        goal = args.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            set_last_exit_code(1)
            return (
                "ERROR: subagent spawn needs 'goal': the task for the"
                " subagent, as a non-empty string."
            )
        result = spawn_subagent(
            goal, name=args.get("name"), runtime_cap_s=runtime_cap_s
        )
        if "error" in result:
            set_last_exit_code(1)
            return "ERROR: " + result["error"]
        return result
    if action in ("check", "message", "kill"):
        subagent_name = args.get("name")
        if not isinstance(subagent_name, str) or not subagent_name.strip():
            set_last_exit_code(1)
            return (
                f"ERROR: subagent {action} needs 'name': the subagent"
                " name the spawn returned."
            )
        if action == "check":
            result = check_subagent(subagent_name)
        elif action == "kill":
            result = kill_subagent(subagent_name, by="model")
        else:
            message_text = args.get("message")
            if not isinstance(message_text, str) or not message_text.strip():
                set_last_exit_code(1)
                return (
                    "ERROR: subagent message needs 'message': the text"
                    " to send, as a non-empty string."
                )
            result = message_subagent(subagent_name, message_text)
        if result.startswith("ERROR:"):
            set_last_exit_code(1)
        return result
    set_last_exit_code(1)
    return (
        f"ERROR: unknown subagent action '{action}'. Available actions:"
        " spawn, check, message, kill. To wait until the spawned subagent"
        " finishes, call the wait_for tool."
    )


def wait_for(name: str, max_wait_s: int | None = None):
    """
    Sleep until a process or subagent spawned with the `process` or `subagent` tools finishes, or until the wait expires. Call it whenever nothing else useful remains while the background work runs. A timeout leaves the work running; call again to keep waiting, or check its output. Collect required outcomes before finishing rather than relying on a completion notice.

    - `name` (string, required): The spawned process or subagent name.
    - `max_wait_s` (integer, optional): Maximum seconds to wait; default 120.
    """
    if (
        not isinstance(max_wait_s, int)
        or isinstance(max_wait_s, bool)
        or max_wait_s <= 0
    ):
        if max_wait_s is not None:
            set_last_exit_code(1)
            return "ERROR: max_wait_s must be a positive number of seconds."
        max_wait_s = load_wait_for_timeout()
    budget = min(max_wait_s, WAIT_FOR_MAX_S)
    container = None if is_unleashed() else get_container()
    registry = (
        registry_for(None, get_runtime_key())
        if is_unleashed()
        else registry_for(container)
    )
    entry = registry.lookup(name)
    if entry is None:
        set_last_exit_code(1)
        return "ERROR: " + unknown_id_error(name)
    kind, record = entry
    deadline = time.monotonic() + budget
    waited = False
    while True:
        entry = registry.lookup(name)
        if entry is None:
            set_last_exit_code(1)
            return "ERROR: " + unknown_id_error(name)
        kind, record = entry
        if record.state != "running":
            if kind == "process":
                return _finished_process_wait(record, container, waited)
            return check_subagent(record.id, registry, container)
        cancel_event = get_cancel_event()
        if cancel_event is not None and cancel_event.is_set():
            raise ToolCancelled()
        if time.monotonic() >= deadline:
            record.last_wait_ended_at = time.time()
            runtime = time.time() - record.started
            if kind != "process" and record.kill_requested.is_set():
                return (
                    f"'{name}' is still stopping after waiting"
                    f" {budget:.0f}s (total runtime {runtime:.0f}s). A"
                    " stop was already requested; it takes effect at the"
                    " subagent's next pause. Call wait_for again to keep"
                    " waiting until it has fully stopped, check its current"
                    " transcript (subagent check), or do other work"
                    " meanwhile."
                )
            return (
                f"'{name}' is still running after waiting {budget:.0f}s"
                f" (total runtime {runtime:.0f}s). It keeps running. Call"
                " wait_for again to keep waiting, check its output with"
                " process check or subagent check, or do other work"
                " meanwhile."
            )
        time.sleep(WAIT_FOR_POLL_INTERVAL_S)
        waited = True


def _finished_process_wait(proc, container, waited: bool) -> str:
    """The wait_for result when the waited process has ended.

    Marks the record collected first: the completion watcher must not
    fire the wake notice for an outcome wait_for just reported itself.
    A probe that still reads running (a kill was recorded but the exit
    marker has not landed) collects nothing and promises the notice, so
    the real exit code still reaches the model. `waited` distinguishes
    a genuine wake (the process ended while this call slept) from a
    process that had already ended before the call, so the timing
    sentence tells the model the truth about when it finished.
    """
    try:
        state, stdout, stderr, ended = check_process_state(container, proc.dir)
    except Exception as exc:
        return f"Process '{proc.id}' ended, but its output is unreadable: {exc}"
    if state == "running":
        return (
            f"Process '{proc.id}': its end is already recorded, but the"
            " exit marker has not landed yet. Wait or check again for the"
            " exit code."
        )
    adopt_end_time(proc, state, ended)
    proc.outcome_collected = True
    return (
        format_process_report(proc, state, stdout, stderr)
        + "\n"
        + _wait_outcome_timing(proc, waited)
    )


def _wait_outcome_timing(proc, waited: bool) -> str:
    """The wait_for timing sentence for an already-ended process.

    A first probe that already reads ended means the process finished
    before this call: either while the model was working since its
    previous wait timed out, or long before. The end stamp against the
    previous wait's end distinguishes the two. Both live on different
    clocks (the stamp is the pod's, the wait's end is the host's), so
    the gap is corrected into the host frame with the record's own
    stamp offset when the launcher's start stamp is available; the
    residual error is the skew drift since the spawn, not the full skew.
    """
    if waited:
        return "It finished during this wait."
    if proc.last_wait_ended_at is None or proc.finished_at is None:
        return "It was already finished when this wait started."
    end = proc.finished_at
    if proc.started_at is not None:
        end += proc.started - proc.started_at
    if end <= proc.last_wait_ended_at:
        return "It was already finished when this wait started."
    gap = end - proc.last_wait_ended_at
    if gap < 1:
        return "It finished moments after your previous wait ended."
    return f"It finished {gap:.0f}s after your previous wait ended."


def _discard_browser_session(reason: str) -> None:
    """Drop the shared tool browser after a command was abandoned mid-flight.

    Reset-on-cancel: a command cancelled mid-flight leaves the shared
    session's page in an unknown state that a later command could land
    on. The teardown runs off the timed path, and the next browser call
    starts a clean browser through the launch budget.
    """
    if SHARED_BROWSER.invalidate():
        get_logger().info("Discarded the tool browser session: %s.", reason)


def _reset_browser():
    """Close the shared browser so the next browser call starts a clean one.

    Called by the server when a chat is reset: the browser lives on the host
    (outside the pod), so it must be torn down separately from the VM. The
    teardown runs in a helper thread: a session that wedged mid-command
    cannot be trusted to close promptly, and the reset must not block.
    """
    if SHARED_BROWSER.invalidate():
        return "Browser session closed."
    return "No browser session was open."


TOOL_REGISTRY = {
    "think": think,
    "execute_command": execute_command,
    "read_file": read_file,
    "edit_file": edit_file,
    "web_search": web_search,
    "browser": browser,
    "inspect_image": inspect_image,
    "speech_to_text": speech_to_text,
    "text_to_speech": text_to_speech,
    "text_to_image": text_to_image,
    "share_file": share_file,
    "ask_user": ask_user,
    "review_work": review_work,
    "process": process,
    "subagent": subagent,
    "wait_for": wait_for,
}
