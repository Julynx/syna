"""Global Docker client, per-thread container registry, and per-call context.

Besides binding containers to threads, this module carries the protocol state
of the tool call currently being dispatched: the pod path where the call's
full output must be saved (`/tool_outputs/`), the exit code reported by
`execute_command`, and the cancel event the harness sets when the call
passes its deadline. Tools set these cooperatively so `parse.py` can build
the `<result>` blocks without coupling every tool to the result protocol.
"""

import itertools
import threading
import time
from contextlib import ExitStack

from bollard import Container, DockerClient, EndpointDiscoveryError

from . import pod_image as _pod_image
from . import pod_init
from .capabilities.rewind import forget_pod as _forget_rewind_pod
from .capabilities.rewind import snapshot as _rewind_snapshot
from .config import get_logger, load_config
from .pod_io import pod_call

CONTAINER_IMAGE = "python:3.14-trixie"

DEFAULT_POD_MEMORY_MB = 8192
DEFAULT_POD_PIDS_LIMIT = 512

_local = threading.local()
_call_context = threading.local()
_call_counter = itertools.count(1)
_exit_stack: ExitStack | None = None
client: DockerClient | None = None
_global_container: Container | None = None
# Reentrant: get_container holds it across create_container, which
# internally re-enters through init_docker_client and the self-heal.
_init_lock = threading.RLock()
_pod_image_lock = threading.Lock()
_active_pod_image: str | None = None


def next_call_index() -> int:
    """Return a monotonically increasing index for numbering tool outputs."""
    return next(_call_counter)


def set_call_output_path(path: str | None) -> None:
    """Record the pod path where the current call's full output belongs."""
    _call_context.output_path = path


def get_call_output_path() -> str | None:
    """Return the output path of the call being dispatched, if any."""
    return getattr(_call_context, "output_path", None)


def set_last_exit_code(exit_code: int | None) -> None:
    """Record the exit code reported by the tool that just finished."""
    _call_context.exit_code = exit_code


def pop_last_exit_code() -> int | None:
    """Return and clear the exit code recorded by the last dispatched tool."""
    exit_code = getattr(_call_context, "exit_code", None)
    _call_context.exit_code = None
    return exit_code


def set_file_fingerprint(fingerprint: str | None) -> None:
    """Record the viewed file fingerprint for repeated-call detection."""
    _call_context.file_fingerprint = fingerprint


def pop_file_fingerprint() -> str | None:
    """Return and clear the viewed file fingerprint of the last tool call."""
    fingerprint = getattr(_call_context, "file_fingerprint", None)
    _call_context.file_fingerprint = None
    return fingerprint


class ToolCancelled(Exception):
    """Raised by a tool that honored the harness's stop request.

    The harness sets the call's cancel event when the deadline passes and
    waits for the worker to exit. A tool that checks the event stops
    promptly and raises this class, so the harness can report the
    deadline notice, the harness stopped the call at its limit, rather
    than an incidental failure message.
    """


def set_cancel_event(event: threading.Event | None) -> None:
    """Record the cancel event of the tool call being dispatched."""
    _call_context.cancel_event = event


def get_cancel_event() -> threading.Event | None:
    """Return the cancel event of the call being dispatched, if any.

    The event is set when the call passes its deadline; sleeps and long
    operations of the tool should end early through it and raise
    `ToolCancelled` once they have unwound. Untimed dispatches register
    no event.
    """
    return getattr(_call_context, "cancel_event", None)


def set_background_level(level: int | None) -> None:
    """Record the subagent nesting depth of the current context.

    Main-agent turns leave it unset (meaning 1). The dispatch layer
    propagates it onto tool worker threads alongside the container, so
    a `subagent` tool call executing deep inside a batch still knows
    how deep the spawning agent itself is.
    """
    _call_context.background_level = level


def get_background_level() -> int:
    """Return the subagent nesting depth of the calling context, from 1."""
    return getattr(_call_context, "background_level", None) or 1


def set_background_allegro(enabled: bool | None) -> None:
    """Record whether the running turn is in Allegro mode.

    Set by `run_turn` and propagated by the dispatch layer like the
    nesting level, so spawned subagents inherit the mode (its prompt
    suffix and timings).
    """
    _call_context.background_allegro = enabled


def get_background_allegro() -> bool:
    """Whether the spawning turn runs in Allegro mode."""
    return bool(getattr(_call_context, "background_allegro", None))


def set_background_record(record) -> None:
    """Record the background-work record of the current context.

    The subagent runner sets its own record before the turn starts, so
    a `process` or `subagent` call executing inside that turn can stamp
    the spawner's name as the spawned work's parent. Main-agent turns
    leave it unset (meaning no parent).
    """
    _call_context.background_record = record


def get_background_record():
    """Return the calling context's own background record, or None."""
    return getattr(_call_context, "background_record", None)


def register_container(container: Container) -> None:
    """Bind a container to the calling thread so tools can resolve it."""
    _local.container = container


def unregister_container() -> None:
    """Unbind the container of the calling thread without destroying it."""
    _local.container = None


def get_registered_container() -> Container | None:
    """Return the container bound to the calling thread, if any."""
    return getattr(_local, "container", None)


def set_runtime_key(runtime_key: object | None) -> None:
    """Bind the active conversation key to the calling thread."""
    _local.runtime_key = runtime_key


def get_runtime_key() -> object | None:
    """Return the active conversation key, if one is bound."""
    return getattr(_local, "runtime_key", None)


def set_cost_sink(sink) -> None:
    """Bind the active turn's cost reporter to the calling thread.

    The sink receives the dollar cost of every recorded model request in
    the calling context: a main session binds its own reporter, a
    subagent session binds a forwarder to its spawner's sink, so
    subagent spend bubbles up to the main conversation's totals. The
    dispatch layer propagates it onto tool worker threads, so a
    `subagent` spawn executed inside a batch picks up the spawner's
    sink.
    """
    _call_context.cost_sink = sink


def get_cost_sink():
    """Return the calling context's cost sink, or None."""
    return getattr(_call_context, "cost_sink", None)


def build_pod_host_config(
    memory_mb: int | None = None, pids_limit: int | None = None
) -> dict:
    """Assemble the pod's HostConfig: init reaping plus resource ceilings.

    The limits protect the host from runaway processes inside the pod; they
    do not restrict what the model may do inside the pod. Values of 0 or
    None leave the corresponding ceiling unset.
    """
    if memory_mb is None:
        memory_mb = load_config().get("pod_memory_mb", DEFAULT_POD_MEMORY_MB)
    if pids_limit is None:
        pids_limit = load_config().get("pod_pids_limit", DEFAULT_POD_PIDS_LIMIT)

    host_config: dict = {"Init": True}
    if memory_mb:
        host_config["Memory"] = int(memory_mb) * 1024 * 1024
    if pids_limit:
        host_config["PidsLimit"] = int(pids_limit)
    return host_config


def _is_connection_error(exc: BaseException) -> bool:
    """Whether an exception looks like a dead engine endpoint."""
    if isinstance(exc, OSError):
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in ("pipe", "socket", "connection", "endpoint", "unreachable")
    )


def _reset_dead_client(*, strict: bool = False) -> None:
    """Drop a Docker client whose engine endpoint went stale.

    The single reset path for the global client, used by
    `create_container`'s self-heal and by `close_docker_client`: the
    client can outlive the engine (Docker Desktop quit, Podman machine
    stopped, host resumed from sleep), leaving every request failing on
    a dead pipe or socket until a restart. The shared pod, if any, is
    destroyed first. With `strict` a failed destroy propagates (shutdown
    path); otherwise it is logged and dropped (self-heal path: with the
    engine gone the pod is unreachable anyway, and the next
    `get_container()` call lazily starts a replacement).
    """
    global _exit_stack, client, _global_container
    log = get_logger()
    with _init_lock:
        if _global_container is not None:
            if strict:
                destroy_container(_global_container)
            else:
                try:
                    destroy_container(_global_container)
                except Exception:
                    log.info(
                        "Could not destroy the shared pod during engine reset.",
                        exc_info=True,
                    )
            _global_container = None
        if _exit_stack is not None:
            stack, _exit_stack = _exit_stack, None
            client = None
            stack.close()


def active_pod_image() -> str:
    """Return the cached preinstalled image when present, else the base image."""
    global _active_pod_image
    if _active_pod_image is not None:
        return _active_pod_image
    if client is None:
        return CONTAINER_IMAGE
    tag = _pod_image.pod_image_tag(CONTAINER_IMAGE)
    if _pod_image.image_exists(client, tag):
        _active_pod_image = tag
        return tag
    return CONTAINER_IMAGE


def prepare_pod_image() -> str | None:
    """Build the cached pod image if needed and select it for future pods."""
    global _active_pod_image
    if client is None:
        init_docker_client()
    with _pod_image_lock:
        tag = _pod_image.ensure_pod_image(client, CONTAINER_IMAGE)
    if tag is not None:
        _active_pod_image = tag
    return tag


def create_container(
    shared_copy_sink=None,
    *,
    volumes: dict[str, str] | None = None,
    name: str | None = None,
    labels: dict[str, str] | None = None,
    copy_shared: bool = True,
    image: str | None = None,
) -> Container:
    """Initialize the shared Docker client if needed and run a new container.

    HostConfig Init runs the container's init process (tini equivalent) so
    orphaned background processes started by model commands are reaped.

    ``volumes`` maps a Docker volume name to its destination path in the
    pod, so per-chat data survives container removal without exposing
    one chat's files to another chat's pod.

    When a cached pod image built by ``prepare_pod_image`` exists, it is
    used instead of the base image so switches do not repeat apt installs.
    The image is still immutable and shared read-only; each container has
    a fresh writable layer and only its own volumes.

    Pod initialization steps (`pod_init`) run right after start and
    block until finished, so the pod is never handed over in a
    half-initialized state; each step logs its own duration and fails
    open. The user's shared directory (`~/.syna/shared`) is copied into
    the pod the same way; when a `shared_copy_sink` is given it receives
    the copy report, so callers with a UI can tell the user what
    landed. Existing workspace volumes are never reseeded.

    A connection-level failure triggers one client reset and retry: a
    mid-session engine death (endpoint gone stale) self-heals through
    bollard's discovery instead of failing every call until restart.
    """
    if client is None:
        init_docker_client()
    selected_image = image or active_pod_image()
    run_options: dict = {
        "command": "sleep infinity",
        "HostConfig": build_pod_host_config(),
    }
    if volumes:
        run_options["volumes"] = volumes
    if name:
        run_options["name"] = name
    if labels:
        run_options["Labels"] = labels
    global _active_pod_image
    try:
        container = client.run_container(selected_image, **run_options)
    except Exception as exc:
        if not _is_connection_error(exc):
            if selected_image == CONTAINER_IMAGE:
                raise
            get_logger().warning(
                "Preinstalled pod image %s failed to start (%s);"
                " falling back to the base image.",
                selected_image,
                exc,
            )
            _active_pod_image = None
            selected_image = CONTAINER_IMAGE
            container = client.run_container(selected_image, **run_options)
        else:
            get_logger().warning(
                "The container engine endpoint appears to have gone stale (%s);"
                " re-initializing the client and retrying once.",
                exc,
            )
            _reset_dead_client()
            init_docker_client()
            container = client.run_container(selected_image, **run_options)
    results = pod_init.run_pod_init_steps(container)
    pod_init.record_init_results(container, results)
    shared_report = pod_init.copy_shared_dir(container) if copy_shared else None
    if shared_report is not None and shared_copy_sink is not None:
        try:
            shared_copy_sink(shared_report)
        except Exception:
            get_logger().exception("Shared-copy sink failed")
    if results.get("rewind"):
        # Seed the snapshot cache with the pristine workspace (shared
        # copy included): the first user message's rewind point then
        # reuses this tree with a single status call, and rewinding to
        # the first message restores the pod exactly as handed over.
        _rewind_snapshot(container)
    return container


def get_container() -> Container:
    """Return the calling thread's container, falling back to a shared one.

    The shared pod is created under `_init_lock`: a check-then-act race
    outside it let two cold-starting sessions each spin up a container,
    with one assigned and the other leaked running forever.
    """
    global _global_container
    from .runtime import is_unleashed

    if is_unleashed():
        raise RuntimeError("Container access is unavailable in unleashed mode.")
    container = getattr(_local, "container", None)
    if container is not None:
        return container
    if _global_container is None:
        with _init_lock:
            if _global_container is None:
                _global_container = create_container()
    return _global_container


def peek_shared_container() -> Container | None:
    """Return the shared container without starting one.

    Inspection commands (/jobs, /kill, the rewind paths) must report a
    missing pod instead of silently bringing one up, so they look
    without creating. Thread-bound containers are not consulted: they
    belong to tool execution, not to the front-ends.
    """
    return _global_container


def destroy_container(container: Container) -> None:
    """Stop and force-remove a container."""
    pod_init.forget_init_results(container)
    _forget_rewind_pod(container)
    pod_call(container.stop)
    pod_call(lambda: container.remove(force=True))


def cleanup_managed_containers() -> int:
    """Remove Syna-managed pods left by a previous server process.

    Workspace, state, and upload volumes are deliberately left intact:
    only stale containers are removed. Fail-open when the engine is not
    reachable so a non-container session still starts.
    """
    if client is None:
        init_docker_client()
    try:
        containers = client.list_containers(show_all=True)
    except Exception:
        get_logger().warning(
            "Could not inspect Docker for stale Syna pods.", exc_info=True
        )
        return 0
    removed = 0
    for container in containers:
        labels = getattr(container, "attrs", {}).get("Labels") or {}
        if labels.get("syna.managed") != "true":
            continue
        try:
            destroy_container(container)
            removed += 1
        except Exception:
            get_logger().warning("Could not remove stale Syna pod.", exc_info=True)
    return removed


def remove_volume(name: str) -> bool:
    """Remove one Syna-managed volume; never fail a chat deletion on it."""
    from bollard.volume import Volume

    if not name:
        return False
    if client is None:
        init_docker_client()
    try:
        Volume(client, {"Name": name}).remove(force=True)
        return True
    except Exception:
        get_logger().warning("Could not remove Docker volume %s", name, exc_info=True)
        return False


def reset_shared_container() -> None:
    """Destroy the shared host-side container so a fresh one is created.

    Used by the CLI's new-chat reset: the next get_container() call
    lazily starts a replacement pod. Thread-bound containers are the
    caller's responsibility and are left untouched.
    """
    global _global_container
    if _global_container is not None:
        destroy_container(_global_container)
        _global_container = None


def engine_error_text(exc: Exception) -> str:
    """Summarize an engine failure for the user, leading with the cause.

    Bollard's structured EndpointDiscoveryError carries what its last
    bring-up attempt said; syna leads with it and points at the log,
    because generic virtualization advice rarely applies on WSL setups,
    where the machine runs fine but its Windows forwarder does not.
    Other exceptions pass through unchanged.
    """
    if isinstance(exc, EndpointDiscoveryError) and exc.last_failure:
        return (
            "The container engine is not reachable."
            f" The last attempt said: {exc.last_failure}."
            " Run `podman machine start` in a terminal for details,"
            " or check the syna log."
        )
    return f"{exc}"


def ensure_engine_ready() -> None:
    """Verify a container engine endpoint is reachable, bringing it up.

    Delegates to bollard's endpoint discovery, which clears stale
    Windows forwarding sockets from an unclean shutdown and starts (and
    initializes, when it does not exist yet) the Podman machine when no
    Docker/Podman pipe or socket is available. Raises an exception with
    an actionable message when no endpoint can be reached.
    """
    log = get_logger()
    log.info("Checking the container engine endpoint...")
    started = time.monotonic()
    DockerClient().close()
    log.info("Container engine endpoint ready in %.1fs.", time.monotonic() - started)


def init_docker_client(*args, **kwargs):
    """Initialize the global Docker client context.

    Serialized: a concurrent caller waits for an in-flight engine
    bring-up instead of failing. A failed constructor rolls the state
    back so the next call retries bringing the engine up instead of
    finding the half-initialized leftovers forever.
    """
    global _exit_stack, client

    with _init_lock:
        if _exit_stack is not None:
            if client is not None:
                return
            stack, _exit_stack = _exit_stack, None
            stack.close()
        stack = ExitStack()
        try:
            client = stack.enter_context(DockerClient(*args, **kwargs))
        except BaseException:
            stack.close()
            raise
        _exit_stack = stack


def close_docker_client():
    """Manually closes the context manager.

    Delegates to the shared reset path with strict semantics: a failed
    shared-pod destroy propagates, so shutdown errors stay visible.
    """
    _reset_dead_client(strict=True)
