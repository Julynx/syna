"""FastAPI web server exposing Syna agent sessions over HTTP and WebSocket."""

import argparse
import asyncio
import base64
import importlib.metadata
import ipaddress
import json
import logging
import math
import os
import queue
import re
import secrets
import shlex
import shutil
import sys
import tempfile
import threading
import time
import tomllib
import uuid
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from posixpath import basename, normpath
from types import FrameType
from typing import Any
from urllib.parse import quote

import selfupdate
import uvicorn
from dotenv import dotenv_values
from fastapi import (
    FastAPI,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

from . import interaction, setup
from .capabilities import processes, rewind, speech, subagents
from .capabilities.imaging import (
    MAX_SERVE_BYTES,
    RECOMPRESS_BYTES,
    fit_image_to_box,
    image_exceeds_box,
)
from .capabilities.tools import _reset_browser
from .config import (
    AUTO_UPDATE_ENV,
    DEFAULT_CONTINUOUS_CONVERSATION,
    DEFAULT_IMAGE_GENERATION_ENABLED,
    DEFAULT_IMAGE_MODEL,
    DEFAULT_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_VOICE,
    DEFAULT_VOICE_ENABLED,
    asset_path,
    default_model_for_base_url,
    get_data_home,
    get_env,
    get_logger,
    load_auto_update_enabled,
    load_checkpoints_enabled,
    load_config,
    read_asset_text,
)
from .conversation.session import (
    DEFAULT_CONTEXT_BUDGET_TOKENS,
    DEFAULT_VERCEL_THINKING_EFFORT,
    AgentSession,
    resolve_context_budget,
    shared_file_metadata,
)
from .paths import get_project_root
from .permissions import (
    ACTION_TOOL_DESCRIPTIONS,
    ACTION_TOOL_LABELS,
    DEFAULT_TOOL_PERMISSIONS,
    load_tool_permissions,
    normalize_tool_permissions,
)
from .pod_init import shared_copy_notice
from .pod_io import pod_copy_from
from .protocol.channel import harness_notice, unwrap_channel, wrap_channel
from .remote_access import load_remote_access
from .remote_gateway import start_remote_gateway
from .runtime import (
    configure_runtime,
    is_unleashed,
    resolve_workspace_path,
    session_storage_path,
    workspace_root,
)
from .session_store import DEFAULT_CHAT_TITLE, SessionStore
from .state import (
    cleanup_managed_containers,
    create_container,
    destroy_container,
    engine_error_text,
    prepare_pod_image,
    register_container,
    remove_volume,
    unregister_container,
)
from .windows_console import WindowsConsoleControlBridge

CONTAINER_START_TIMEOUT_S = 120
EVENT_LOG_MAX_ITEMS = 500
CONTAINER_STARTING_TEXT = "Preparing execution environment, please wait..."
IMAGE_CACHE_LIMIT = 32
# Uploads buffer fully in RAM before landing in the pod or workspace;
# the cap keeps one request from spiking the process's memory.
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
SERVER_ENTRY_POINT = "syna-server"
DEFAULT_SHUTDOWN_GRACE_SECONDS = 10

# Web slash commands the server accepts. The web UI's own registry
# (including its local /help) mirrors this list; here is the boundary.
WEB_COMMANDS = frozenset({"compact"})


def _handle_web_command(record: "SessionRecord", data: dict) -> None:
    """Route one web slash command; the worker runs it between turns.

    The WEB_COMMANDS whitelist is the authoritative gate for what the
    web UI's client-side registry may send. A submission while a
    question is pending is refused: commands have no answer semantics.
    """
    name = str(data.get("name", "")).strip().lower()
    if name not in WEB_COMMANDS:
        record.push({"type": "error", "text": f"Unknown command: /{name or '?'}"})
    elif record.pending_question.active:
        record.push({"type": "error", "text": "Answer the pending question first."})
    else:
        record.enqueue_message(
            {"kind": "command", "name": name, "id": str(data.get("id", ""))}
        )


SERVED_IMAGE_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# The bundled UI assets are read-only for the process; caching the text
# keeps every page load from re-reading 200+ KB from disk.
_ui_html_cache: dict[str, str] = {}


def _ui_html(name: str) -> str:
    """Return a bundled UI asset's text, read once per process."""
    html = _ui_html_cache.get(name)
    if html is None:
        html = read_asset_text(name)
        _ui_html_cache[name] = html
    return html


config = load_config()
logger = get_logger()
REMOTE_ACCESS = load_remote_access(get_env())
if REMOTE_ACCESS is not None:
    logger.info(
        "Remote access enabled for %s (owner %s).",
        REMOTE_ACCESS.origin,
        REMOTE_ACCESS.owner,
    )
speech_settings = speech.load_speech_settings()

_sessions: dict[str, "SessionRecord"] = {}
_registry_lock = threading.Lock()
_session_store: SessionStore | None = None
_session_store_lock = threading.Lock()
_switch_locks: dict[str, threading.Lock] = {}
_switch_locks_guard = threading.Lock()
_tab_leases: dict[str, dict] = {}
_tab_leases_lock = threading.Lock()


def _tab_lease_for(client_id: str) -> dict | None:
    """Return a copy of the client's current browser-tab lease."""
    with _tab_leases_lock:
        lease = _tab_leases.get(client_id)
        return dict(lease) if lease else None


def _acquire_tab_lease(client_id: str, tab_id: str, *, takeover: bool = False) -> bool:
    """Grant, keep, or take over a client's interactive browser tab."""
    if not tab_id:
        return True
    with _tab_leases_lock:
        lease = _tab_leases.get(client_id)
        if lease and lease["tab_id"] != tab_id:
            if not takeover:
                return False
            subscriber = lease.get("subscriber")
            if subscriber is not None:
                subscriber.put({"type": "tab_locked"})
        _tab_leases[client_id] = {
            "tab_id": tab_id,
            "conn_id": None,
            "subscriber": None,
        }
    return True


def _attach_tab_connection(
    client_id: str, tab_id: str, connection_id: str, subscriber
) -> dict | None:
    """Bind an accepted WebSocket to the tab lease, or return the old lease."""
    if not tab_id:
        return None
    with _tab_leases_lock:
        lease = _tab_leases.get(client_id)
        if lease is None:
            _tab_leases[client_id] = {
                "tab_id": tab_id,
                "conn_id": connection_id,
                "subscriber": subscriber,
            }
            return None
        if lease["tab_id"] != tab_id:
            return dict(lease)
        lease["conn_id"] = connection_id
        lease["subscriber"] = subscriber
        return None


def _detach_tab_connection(client_id: str, tab_id: str, connection_id: str) -> None:
    """Release a lease only when its current connection has gone away."""
    if not tab_id:
        return
    with _tab_leases_lock:
        lease = _tab_leases.get(client_id)
        if (
            lease
            and lease["tab_id"] == tab_id
            and lease.get("conn_id") == connection_id
        ):
            _tab_leases.pop(client_id, None)


def _tab_is_current(client_id: str, tab_id: str) -> bool:
    """Whether a tab still owns the client's interactive lease."""
    if not tab_id:
        return True
    with _tab_leases_lock:
        lease = _tab_leases.get(client_id)
        return bool(lease and lease["tab_id"] == tab_id)


def get_session_store() -> SessionStore:
    """Return the process-wide persistent chat store."""
    global _session_store
    if _session_store is None:
        with _session_store_lock:
            if _session_store is None:
                _session_store = SessionStore()
    return _session_store


def _switch_lock_for(client_id: str) -> threading.Lock:
    """Return the serialization lock for one client's session switches."""
    with _switch_locks_guard:
        lock = _switch_locks.get(client_id)
        if lock is None:
            lock = threading.Lock()
            _switch_locks[client_id] = lock
        return lock


class SessionRecord:
    """Owns one client's agent session, container, queues and shared files.

    The inbox is a deque under a condition instead of a queue.Queue:
    "Send now" removes a specific queued item, which a Queue cannot do
    safely. One delivery queue per connected WebSocket: every open
    surface (a reloaded tab, a second window, the desktop app) receives
    every event, instead of a shared queue splitting them between
    connections."""

    def __init__(
        self,
        client_id: str,
        chat_id: str | None = None,
        *,
        store: SessionStore | None = None,
    ):
        self.client_id = client_id
        self.chat_id = chat_id or client_id
        self.store = store
        self.fenced = threading.Event()
        self._transcript_lock = threading.Lock()
        self.inbox: deque = deque()
        self.inbox_ready = threading.Condition()
        self.event_log: list[dict] = []
        self.event_log_lock = threading.Lock()
        self.subscribers: list[queue.Queue] = []
        self.shared: dict[str, dict] = {}
        self.pending_question = interaction.PendingQuestion()
        self._interaction_lock = threading.Lock()
        self.image_cache: dict[str, Path] = {}
        self.tmp_dir = Path(tempfile.mkdtemp(prefix=f"syna-{client_id[:8]}-"))
        self.container = None
        self.container_ready = threading.Event()
        if is_unleashed():
            self.container_ready.set()
        self.container_starting = not is_unleashed() and store is not None
        self.busy = threading.Event()
        self.pending_rewind: dict | None = None
        self.checkpoints_enabled = load_checkpoints_enabled()
        self.connected = False
        self.shutdown = threading.Event()
        self.last_activity = time.time()
        self.session = AgentSession(
            on_event=self._on_session_event,
            emit_tool_errors=True,
            persist_outputs=True,
            session_id=self.chat_id,
            context_budget_tokens=resolve_context_budget(
                (get_env().get("MODEL") or "").strip()
                or default_model_for_base_url(get_env().get("BASE_URL"))
            ),
        )
        if self.store is not None:
            state = self.store.load_transcript(self.chat_id)
            if state:
                try:
                    self.session.import_state(state)
                except Exception:
                    logger.exception(
                        "Could not restore transcript for chat %s", self.chat_id
                    )
            self.event_log = self.store.load_events(self.chat_id)
        if is_unleashed():
            registry = processes.registry_for(None, self.session.runtime_key)
            registry.event_sink = self._on_subagent_event
            registry.completion_sink = self._on_background_completion
            self.push(
                {
                    "type": "info",
                    "text": (
                        "Unleashed mode is active. Tools can access host files"
                        " and processes without container isolation. WebUI"
                        " sessions share the launch directory."
                    ),
                }
            )
        self.worker = threading.Thread(
            target=self._run_worker,
            name=f"syna-worker-{client_id[:8]}",
            daemon=True,
        )
        self.worker.start()

    def touch(self):
        self.last_activity = time.time()

    def push(self, event: dict, persistent: bool = True):
        """Log an event, persist it when needed, and notify connected tabs."""
        store = getattr(self, "store", None)
        if persistent and store is not None:
            try:
                seq = store.append_event(
                    getattr(self, "chat_id", self.client_id), event
                )
                event = {**event, "event_seq": seq}
            except Exception:
                logger.exception("Could not persist event for chat %s", self.chat_id)
        with self.event_log_lock:
            if persistent:
                if event.get("type") == "usage":
                    self.event_log = [
                        logged
                        for logged in self.event_log
                        if logged.get("type") != "usage"
                    ]
                self.event_log.append(event)
                if len(self.event_log) > EVENT_LOG_MAX_ITEMS:
                    self.event_log.pop(0)
            for subscriber in self.subscribers:
                subscriber.put(event)
        return event

    def push_usage(self, event: dict):
        """Deliver a usage event and keep only the latest one in the log.

        Usage is idempotent state, not history: the log holds one entry
        showing the session's latest numbers, so the replay cap is
        never flooded with one event per request, older chat rows are
        never evicted, and a reloaded page restores the chip with the
        current values while the server session still exists.
        """
        self.push(event)

    def _persist_transcript(self):
        """Snapshot the model transcript and rewind references."""
        store = getattr(self, "store", None)
        if store is None:
            return
        try:
            state = self.session.export_state()
        except Exception:
            logger.exception("Could not serialize transcript for %s", self.chat_id)
            return
        try:
            lock = getattr(self, "_transcript_lock", None)
            if lock is not None:
                with lock:
                    store.save_transcript(self.chat_id, state)
            else:
                store.save_transcript(self.chat_id, state)
        except Exception:
            logger.exception("Could not persist transcript for %s", self.chat_id)

    def wait_for_container(self, timeout: float = CONTAINER_START_TIMEOUT_S):
        """Block until this session's container is running."""
        if not self.container_ready.wait(timeout=timeout):
            raise TimeoutError("Container did not start in time.")

    def background_registry(self, peek: bool = False):
        """Resolve this session's background registry for its execution mode."""
        runtime_key = getattr(getattr(self, "session", None), "runtime_key", None)
        if is_unleashed():
            if peek:
                return processes.peek_registry(None, runtime_key)
            return processes.registry_for(None, runtime_key)
        if self.container is None:
            return None
        if peek:
            return processes.peek_registry(self.container)
        return processes.registry_for(self.container)

    def share_file(self, metadata: dict):
        """Copy an shared pod path to the host and register it for download."""
        source_path = metadata["path"]
        name = metadata["name"]
        is_dir = metadata["is_dir"]
        token = uuid.uuid4().hex

        copy_dir = self.tmp_dir / token
        if not self.tmp_dir.exists():
            logger.warning(
                "Temp dir for session %s was removed; recreating it",
                self.client_id,
            )
            self.tmp_dir.mkdir(parents=True)
        copy_dir.mkdir()
        if is_unleashed():
            source = resolve_workspace_path(source_path)
            source_copy = copy_dir / name
            if source.is_dir():
                shutil.copytree(source, source_copy)
            else:
                shutil.copy2(source, source_copy)
        else:
            pod_copy_from(self.container, source_path, str(copy_dir))
            source_copy = copy_dir / name

        if is_dir:
            archive_base = self.tmp_dir / token
            archive_path = Path(
                shutil.make_archive(str(archive_base), "zip", str(source_copy))
            )
            name = f"{name}.zip"
            host_path = archive_path
        else:
            host_path = source_copy

        self.shared[token] = {
            "name": name,
            "path": str(host_path),
            "size": host_path.stat().st_size,
        }
        logger.info(
            "Shared '%s' as token %s for session %s", source_path, token, self.client_id
        )
        self.push(
            {
                "type": "file",
                "name": name,
                "size": self.shared[token]["size"],
                "url": f"/api/files/{self.client_id}/{token}",
            }
        )

    def answer_pending_question(
        self, answer: str, include_kind: bool = False
    ) -> bool | tuple[bool, bool]:
        """Deliver a client's answer to the pending ask_user question.

        Returns False when no question is pending, so a stale or
        duplicated answer is ignored instead of resolved twice.
        """
        resolved = self.pending_question.resolve(answer)
        permission = self.pending_question.take_permission() if resolved else False
        if include_kind:
            return resolved, permission
        return resolved

    def release_pending_question(self) -> None:
        """Unblock a pending ask_user question with a cancellation sentinel.

        Called when the user stops the task, starts a new chat, or the
        session is torn down: the blocked tool unwinds as a failed call
        and the turn ends cleanly.
        """
        self.pending_question.resolve(None)

    def _answer_question(self, question_text: str, choices: list) -> str:
        """Push one ask_user question to the client and wait for the answer.

        Runs on the tool worker thread; returns the user's answer, or
        raises InteractionCancelled when the question is released.
        """
        with self._interaction_lock:
            is_permission = "Allow this call to " in question_text
            answers = self.pending_question.open(is_permission)
            request_id = uuid.uuid4().hex
            self.push(
                {
                    "type": "interaction_request",
                    "id": request_id,
                    "question": question_text,
                    "choices": choices,
                    "permission": is_permission,
                }
            )
            try:
                answer = answers.get()
            finally:
                self.pending_question.resolve(None)
                self.push({"type": "interaction_resolved", "id": request_id})
            if answer is None:
                raise interaction.InteractionCancelled(
                    "The user stopped the task before answering."
                )
            return answer

    def teardown(self):
        """Signal the worker to stop; it releases the container and temp files."""
        fenced = getattr(self, "fenced", None)
        if fenced is not None:
            fenced.set()
        self.release_pending_question()
        self.session.cancel("session teardown")
        self.shutdown.set()
        with self.inbox_ready:
            self.inbox_ready.notify_all()
        self.stop_background_work()

    def request_switch_stop(self):
        """Let the current tool finish, then stop without a response turn.

        This is deliberately not ``session.cancel``: the user is merely
        opening another chat.  The running tool may finish at its own
        boundary, but no further model request or tool call may start.
        """
        self.fenced.set()
        self.session.request_switch_stop()
        self.release_pending_question()
        self.stop_background_work()
        self._freeze_pending_messages()

    def _freeze_item(self, item: dict) -> None:
        """Persist one not-started user message in the frozen state."""
        if item.get("kind") != "message" or item.get("bg_id"):
            return
        item_id = item.get("id")
        content = item.get("content")
        if not item_id or content is None:
            return
        store = getattr(self, "store", None)
        if store is not None:
            store.add_frozen_message(
                self.chat_id,
                item_id,
                content,
                allegro=bool(item.get("allegro")),
            )
        self.push({"type": "queued_message_frozen", "id": item_id})

    def _freeze_pending_messages(self):
        """Move accepted but not-started follow-ups to the frozen state."""
        pending: list[dict] = []
        with self.inbox_ready:
            pending.extend(self.inbox)
            self.inbox.clear()
        pending.extend(self.session.take_injections())
        for item in pending:
            self._freeze_item(item)

    def requeue_frozen(self, message_id: str) -> bool:
        """Return one explicitly frozen message to this chat's queue."""
        if self.fenced.is_set() or not message_id:
            return False
        if self.store is not None:
            stored = self.store.pop_frozen(self.chat_id, message_id)
            if stored is None:
                return False
            item = {
                "kind": "message",
                "id": stored["id"],
                "content": stored["content"],
                "allegro": bool(stored["allegro"]),
                "was_queued": True,
            }
        else:
            return False
        self.enqueue_message(item)
        self.push({"type": "queued_message_state", "id": message_id, "state": "slow"})
        return True

    def stop_background_work(self):
        """Stop this session's subagents and forget the registry.

        Called on teardown (new chat, janitor reaping, server
        shutdown): the pod is about to be destroyed, so its processes
        die with it, and the subagent runners only need to stop
        cleanly and record why. Registry entries are per-session; the
        drop keeps the host-side table from leaking them.
        """
        runtime_key = getattr(getattr(self, "session", None), "runtime_key", None)
        if self.container is None and not is_unleashed():
            return
        registry = self.background_registry()
        if is_unleashed():
            processes.stop_running_background_work(
                None,
                runtime_key=runtime_key,
                settle_timeout_s=processes.SUBAGENT_SETTLE_S,
            )
        with registry.lock:
            records = list(registry.subagents.values())
        for record in records:
            if record.state != "running":
                continue
            record.stopped_by = "teardown"
            record.kill_requested.set()
            if record.session is not None:
                record.session.cancel("session teardown")
        if is_unleashed():
            processes.drop_registry(None, runtime_key)
        elif self.container is not None:
            processes.drop_registry(self.container)

    def _on_subagent_event(self, subagent_id: str, event: dict):
        """Stream one subagent event to connected clients.

        Non-persistent: the subagent viewer fetches the recorded
        history from the registry on open, so replaying every stream
        event into the reconnect history would flood it and evict the
        main conversation.
        """
        fenced = getattr(self, "fenced", None)
        if fenced is not None and fenced.is_set():
            return
        self.push(
            {"type": "subagent_message", "subagent_id": subagent_id, **event},
            persistent=False,
        )

    def _on_background_completion(self, notice: dict):
        """Announce finished background work and wake the worker.

        The done event is persistent (a compact row the client keeps)
        and always fires: the panel is a chat-level view of every
        spawn. The model-facing notice goes only to the spawner: a
        nested subagent receives it as an injection into its live
        turn, and a top-level spawn's notice travels through the same
        inbox user messages take, waking an idle worker or queueing
        behind an active turn as a harness notice. A notice whose
        parent is settled or gone is dropped, never re-routed to the
        top level. When a report already returned the final outcome,
        the notice is suppressed instead: work that ends on its own
        must reach the model exactly once. The queued item keeps the
        background identity so the worker can drop it at dequeue time
        if the outcome is collected in between.
        """
        fenced = getattr(self, "fenced", None)
        if fenced is not None and fenced.is_set():
            return
        self.push(
            {
                "type": "background_done",
                "id": notice.get("id"),
                "kind": notice.get("kind"),
                "summary": notice.get("summary"),
            }
        )
        model_notice = notice.get("model_notice")
        if not model_notice:
            return
        kind = notice.get("kind")
        background_id = notice.get("id")
        parent_id = notice.get("parent_id")
        if kind and background_id and self._wait_for_collected(kind, background_id):
            return
        if kind and background_id and parent_id:
            self._deliver_to_parent(parent_id, kind, background_id, model_notice)
            return
        self.enqueue_message(
            {
                "kind": "message",
                "id": uuid.uuid4().hex,
                "bg_kind": kind,
                "bg_id": background_id,
                "content": wrap_channel("HARNESS_NOTICE", harness_notice(model_notice)),
            }
        )

    def _deliver_to_parent(
        self, parent_id: str, kind: str, background_id: str, model_notice: str
    ) -> bool:
        """Inject a completion notice into the spawning subagent's turn.

        Returns whether it was delivered. Only a live, unsettled
        subagent parent takes the notice: the registry lookup covers
        unknown parents, `subagent_is_settled` covers killed and
        cap-stopped ones, and a missing session means the turn is
        already over. A dropped notice is logged, never re-routed to
        the top level: the panel still lists the completion, and the
        artifacts stay in the pod. Parentless work (spawned by the
        top-level agent) never enters here; the caller enqueues its
        notice directly.
        """
        registry = self.background_registry(peek=True)
        entry = registry.lookup(parent_id) if registry is not None else None
        if entry is None:
            logger.info(
                "Dropping the completion notice for '%s': its parent"
                " '%s' is not registered.",
                background_id,
                parent_id,
            )
            return False
        parent_kind, parent = entry
        session = parent.session
        if (
            parent_kind != "subagent"
            or subagents.subagent_is_settled(parent)
            or session is None
        ):
            logger.info(
                "Dropping the completion notice for '%s': its parent"
                " '%s' is no longer running.",
                background_id,
                parent_id,
            )
            return False
        session.queue_injection(
            {
                "kind": "message",
                "id": uuid.uuid4().hex,
                "bg_kind": kind,
                "bg_id": background_id,
                "notice_text": model_notice,
                "content": wrap_channel("HARNESS_NOTICE", harness_notice(model_notice)),
            }
        )
        return True

    def _wait_for_collected(self, kind: str, background_id: str) -> bool:
        """Whether the model already collected this record's outcome.

        wait_for, check, and kill all report a finished record's final
        outcome and set its collected flag when they do.
        """
        registry = self.background_registry(peek=True)
        if registry is None:
            return False
        entry = registry.lookup(background_id)
        return entry is not None and entry[1].outcome_collected

    def _notice_is_stale(self, item: dict) -> bool:
        """Whether a queued background notice lost the race to a report.

        wait_for, check, and kill set the record's collected flag when
        they return the final outcome; a notice enqueued before that
        must not wake the model with the same outcome a second time.
        """
        background_id = item.get("bg_id")
        if not background_id:
            return False
        return self._wait_for_collected(item.get("bg_kind") or "", background_id)

    def _merge_notice_batch(self, first: dict) -> dict:
        """Join every pending background notice into one wake message.

        Completion notices queue while a turn runs, and draining them
        one per turn burns a model round trip each. Notice items still
        at the head of the inbox ride along with the first one (a
        non-notice message stops the sweep and keeps its place), minus
        the ones whose outcome the model already collected. The bodies
        merge under a single channel wrapper, the same shape batched
        tool results use.

        Anything that is not itself a background notice (a queued user
        message above all) passes through untouched: its content is
        not channel-framed and must never be rewritten here.
        """
        if not first.get("bg_id"):
            return first
        items = [first]
        with self.inbox_ready:
            while self.inbox and self.inbox[0].get("bg_id"):
                items.append(self.inbox.popleft())
        bodies = []
        dropped = []
        for entry in items:
            if self._notice_is_stale(entry):
                dropped.append(str(entry.get("bg_id")))
                continue
            unwrapped = unwrap_channel(entry.get("content") or "")
            bodies.append(unwrapped[1] if unwrapped else entry.get("content", ""))
        if dropped:
            logger.info(
                "Dropping %d completion notices whose outcomes the model"
                " already collected: %s.",
                len(dropped),
                ", ".join(dropped),
            )
        if not bodies:
            return None
        first["content"] = wrap_channel("HARNESS_NOTICE", "\n\n".join(bodies))
        return first

    def _decorate_rewind_state(self, event: dict) -> dict:
        """Add availability to a session's rewind_state event.

        Availability needs the checkpoints setting, the pod, and its
        prepared store: git installed by the init step. The event's
        deltas apply to the messages with a live snapshot on the current
        pod.
        """
        decorated = dict(event)
        decorated["available"] = self.checkpoints_enabled and (
            rewind.available_for_host()
            if is_unleashed()
            else self.container is not None and rewind.available_for(self.container)
        )
        return decorated

    def _on_session_event(self, event: dict):
        if event.get("type") == "rewind_state":
            event = self._decorate_rewind_state(event)
        if event.get("type") == "usage":
            # One replace-in-place log entry: a reloaded page restores
            # the chip with the session's latest numbers, a new chat
            # starts from an empty log, and the per-request events
            # never flood the replay cap or evict real chat rows.
            self.push_usage(event)
            return
        metadata = shared_file_metadata(event)
        if metadata is not None:
            try:
                self.share_file(metadata)
            except Exception as exc:
                logger.exception("Failed to share file for session %s", self.client_id)
                self.push({"type": "error", "text": f"Could not share file: {exc}"})
            event = {key: value for key, value in event.items() if key != "output"}
        self.push(event)
        self._persist_transcript()

    def enqueue_message(self, item: dict):
        """Add one message to the session's inbox and wake the worker."""
        with self.inbox_ready:
            self.inbox.append(item)
            self.inbox_ready.notify()

    def take_message(self, item_id: str) -> dict | None:
        """Remove and return the queued item with this id, if present."""
        with self.inbox_ready:
            for index, item in enumerate(self.inbox):
                if item.get("id") == item_id:
                    del self.inbox[index]
                    return item
        return None

    def _requeue_front(self, item: dict):
        """Put one item back at the head of the inbox (engine retry)."""
        with self.inbox_ready:
            self.inbox.appendleft(item)

    def _next_message(self, timeout: float) -> dict | None:
        """Wait for an inbox item, returning None on timeout."""
        with self.inbox_ready:
            if not self.inbox:
                self.inbox_ready.wait(timeout=timeout)
            return self.inbox.popleft() if self.inbox else None

    def _inbox_contains(self, item_id: str) -> bool:
        """Whether an inbox item with this id is still waiting."""
        with self.inbox_ready:
            return any(item.get("id") == item_id for item in self.inbox)

    def send_queued_now(self, item_id: str) -> bool:
        """Promote a slow-queued message to fast delivery and notify clients.

        A busy session receives the item as a pending injection at the next
        request boundary; an idle session puts it back in the inbox for its
        next turn. The state event is logged before delivery so reconnects
        replay slow then fast before the message becomes a bubble.
        """
        item = self.take_message(item_id)
        if item is None:
            return False
        self.push({"type": "queued_message_state", "id": item_id, "state": "fast"})
        if self.busy.is_set():
            self.session.queue_injection(item)
        else:
            self.enqueue_message(item)
        return True

    def revert_queued_message(self, item_id: str) -> bool:
        """Move a fast-queued message back to slow-queued delivery.

        A pending injection is withdrawn and appended to the inbox so it
        runs after the current turn. An item already back in the inbox
        only needs its slow state broadcast. A message that was already
        delivered cannot be reverted.
        """
        item = self.session.withdraw_injection(item_id)
        if item is not None:
            self.enqueue_message(item)
            self.push({"type": "queued_message_state", "id": item_id, "state": "slow"})
            return True
        if self._inbox_contains(item_id):
            self.push({"type": "queued_message_state", "id": item_id, "state": "slow"})
            return True
        return False

    def cancel_queued_message(self, item_id: str) -> bool:
        """Delete a queued message from the inbox or pending injections.

        The removal event is logged even for a stale id so every open
        client clears a pill whose message already left the queue, and a
        replayed history never resurrects a cancelled pill.
        """
        removed = self.take_message(item_id) is not None
        if not removed:
            removed = self.session.withdraw_injection(item_id) is not None
        store = getattr(self, "store", None)
        if not removed and store is not None:
            removed = store.pop_frozen(self.chat_id, item_id) is not None
        self.push({"type": "queued_message_removed", "id": item_id})
        return removed

    def _requeue_injections(self):
        """Return undelivered "Send now" injections to the inbox.

        A turn that ends before an opening arrives (final response,
        error, user stop) would otherwise silently drop an injected
        message; back as an inbox item it runs as the next turn instead.
        A requeued user message returns to the slow state so its pill
        stops claiming it is still sending at the next tool gap.
        """
        for item in self.session.take_injections():
            self.enqueue_message(item)
            if (
                item.get("kind") == "message"
                and item.get("id")
                and not item.get("bg_id")
            ):
                self.push(
                    {
                        "type": "queued_message_state",
                        "id": item["id"],
                        "state": "slow",
                    }
                )

    def _run_worker(self):
        """Own this session's container and process the inbox sequentially.

        A message whose container could not start is never dropped: it goes
        back to the head of the queue (its pill stays honest) and the
        engine bring-up is retried after a pause. The queued pill becomes a
        chat bubble exactly when the message leaves the queue and starts
        its turn. A rewind request is an inbox item like a message, so it
        runs strictly between turns.
        """
        if not is_unleashed() and not self.fenced.is_set():
            self._start_container()
        else:
            self.container_starting = False
        try:
            while not self.shutdown.is_set() and not self.fenced.is_set():
                item = self._next_message(timeout=1.0)
                if item is None:
                    continue
                if self.fenced.is_set():
                    self._freeze_item(item)
                    continue
                if item.get("kind") == "rewind":
                    if (
                        not is_unleashed()
                        and self.container is None
                        and item.get("mode") == "all"
                    ):
                        self._start_container()
                    self._execute_rewind(item)
                    continue
                if item.get("kind") == "command":
                    self._execute_command(item)
                    continue
                if item.get("kind") != "message":
                    continue
                item = self._merge_notice_batch(item)
                if item is None:
                    continue
                if not is_unleashed() and self.container is None:
                    self._start_container()
                if not is_unleashed() and self.container is None:
                    self._requeue_front(item)
                    self.shutdown.wait(5.0)
                    continue
                if item.get("was_queued"):
                    self.push(
                        {
                            "type": "user_message",
                            "content": item["content"],
                            "id": item.get("id"),
                        }
                    )
                self.session.clear_cancel()
                self._run_turn(
                    item["content"],
                    bool(item.get("allegro")),
                    self._rewind_info_for(item),
                )
                self._run_pending_rewind()
                self._requeue_injections()
        finally:
            unregister_container()
            self._persist_transcript()
            if self.container is not None:
                try:
                    destroy_container(self.container)
                except Exception:
                    logger.exception(
                        "Container cleanup failed for session %s", self.client_id
                    )
            try:
                self.session.close()
            except Exception:
                logger.exception(
                    "Model client cleanup failed for session %s", self.client_id
                )
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
            logger.info("Session %s torn down", self.client_id)

    def _start_container(self):
        """Create the session container, reporting failures as an event.

        The starting flag lets a WebSocket connecting mid-initialization
        show the status pill: the event pushed here races the
        subscriber's registration (the worker starts before the
        WebSocket handler registers), so it is not relied upon for the
        first connection. Non-persistent, so reconnects never replay a
        stale status; the connect path re-pushes it while it is true.

        The worker stays alive when creation fails, so the user's next
        message retries bringing the engine up instead of the session
        going silent forever.
        """
        self.container_starting = True
        self.push(
            {"type": "preparing", "text": CONTAINER_STARTING_TEXT},
            persistent=False,
        )
        previous_epoch = 0
        volumes = None
        container_name = None
        labels = None
        try:
            if self.store is not None:
                chat = self.store.get_chat(self.client_id, self.chat_id)
                if chat is None:
                    raise RuntimeError(f"Chat {self.chat_id} no longer exists.")
                previous_epoch = int(chat.get("environment_epoch") or 0)
                volumes = {
                    chat["workspace_volume"]: "/workspace",
                    chat["state_volume"]: "/var/lib/syna",
                    chat["uploads_volume"]: str(
                        config.get("upload_dest", "/home/user/uploads")
                    ),
                }
                container_name = (
                    f"syna-{self.client_id[:10]}-{self.chat_id[:12]}-"
                    f"{previous_epoch + 1}-{uuid.uuid4().hex[:6]}"
                )
                labels = {
                    "syna.managed": "true",
                    "syna.client": self.client_id,
                    "syna.chat": self.chat_id,
                }
            self.container = create_container(
                shared_copy_sink=self._on_shared_copy,
                volumes=volumes,
                name=container_name,
                labels=labels,
                copy_shared=previous_epoch == 0,
            )
        except Exception as exc:
            logger.exception("Container creation failed for session %s", self.client_id)
            self.container_starting = False
            self.push(
                {
                    "type": "error",
                    "text": f"Could not start container: {engine_error_text(exc)}",
                }
            )
            return
        register_container(self.container)
        registry = processes.registry_for(self.container)
        registry.event_sink = self._on_subagent_event
        registry.completion_sink = self._on_background_completion
        pod_identity = id(self.container)
        for point in self.session.rewind_points.values():
            point["pod"] = pod_identity
        if self.store is not None:
            epoch = self.store.increment_environment_epoch(self.chat_id)
            if previous_epoch > 0:
                self.session.append_reset_notice()
            logger.info("Container ready for chat %s (epoch %d)", self.chat_id, epoch)
            self._persist_transcript()
        else:
            logger.info("Container ready for session %s", self.client_id)
        self.container_ready.set()
        self.container_starting = False
        self.push({"type": "ready"}, persistent=False)

    def _on_shared_copy(self, report: dict):
        """Record the pod-init shared copy as persistent chat history.

        Persistent on purpose: non-persistent pushes race the first
        WebSocket's subscriber registration and would be lost, while
        this one is replayed as history by every client that connects
        to the session.
        """
        self.push({"type": "info", "text": shared_copy_notice(report)})

    def _rewind_info_for(self, item: dict) -> dict | None:
        """Snapshot the workspace before a turn; the rewind point's data.

        Returns None when checkpoints are disabled or the pod cannot
        snapshot (rewind unavailable, snapshot failed, pod gone): the
        message then simply gets no undo button. Background notices run
        turns too but are not user messages - no snapshot, no point.
        """
        if (
            not self.checkpoints_enabled
            or (self.container is None and not is_unleashed())
            or item.get("bg_id")
        ):
            return None
        snap = (
            rewind.snapshot_host()
            if is_unleashed()
            else rewind.snapshot(self.container)
        )
        if snap is None:
            return None
        runtime_id = (
            id(self.session.runtime_key) if is_unleashed() else id(self.container)
        )
        return {"key": item.get("id"), "snap": snap, "pod": runtime_id}

    def _run_pending_rewind(self):
        """Run the rewind a user requested while the last turn was busy.

        The websocket handler cancelled the turn exactly like the stop
        button does and parked the request; it executes here, when the
        stop has taken effect and before anything else leaves the inbox.
        """
        request = self.pending_rewind
        if request is None:
            return
        self.pending_rewind = None
        if (
            request.get("mode") == "all"
            and self.container is None
            and not is_unleashed()
        ):
            self._start_container()
        self._execute_rewind(request)

    def _stop_background_for_rewind(self) -> int:
        """Stop every process and subagent before a workspace rollback.

        The shared sweep marks each record collected before the kill
        (suppressing the model-facing completion notice exactly once),
        repeats until no work is running or the settle budget expires,
        and fails open. Each stop is announced as a synthetic
        `background_done` event so the work panel stays honest
        immediately.
        """
        options = {
            "on_stopped": lambda kind, record, summary: self.push(
                {
                    "type": "background_done",
                    "id": record.id,
                    "kind": kind,
                    "summary": summary,
                }
            )
        }
        if is_unleashed():
            options["runtime_key"] = self.session.runtime_key
        return processes.stop_running_background_work(self.container, **options)

    def _execute_command(self, item: dict):
        """Run one queued web slash command between turns.

        Commands are model-only (no pod involved), so they run even when
        the session's container never came up. The session reports its
        own progress and failures through its events; the guard below
        only covers unexpected routing errors.
        """
        name = str(item.get("name", ""))
        try:
            if name == "compact":
                self.session.compact_now()
        except Exception:
            logger.exception("Command /%s failed for session %s", name, self.client_id)
            self.push({"type": "error", "text": f"/{name} failed."})

    def _execute_rewind(self, request: dict):
        """Truncate the conversation back to a rewind point.

        "Messages only" rewrites history alone. "Messages & changes"
        stops the pod's background work (a rollback must not race it),
        then destructively restores the workspace snapshot - files
        first: a failed restore leaves every message in place. Only
        after the history truncation succeeds is anything committed: the
        persistent event log is cut at the chosen message and a
        `history_rewind` event rebuilds every connected client.

        Everything queued but not started dies with a successful rewind:
        inbox items and pending injections were sent after the chosen
        message and have no place in the rewound timeline. A rewind
        request already in the inbox survives the purge, so a click
        during the busy-clear window is never swallowed.
        """
        key = str(request.get("id", ""))
        point = self.session.rewind_points.get(key)
        if point is None:
            self.push(
                {
                    "type": "error",
                    "text": "That message can no longer be rewound.",
                }
            )
            return
        if request.get("mode") == "all":
            current_runtime_id = (
                id(self.session.runtime_key)
                if is_unleashed()
                else id(self.container)
                if self.container is not None
                else None
            )
            if current_runtime_id is None or point["pod"] != current_runtime_id:
                self.push(
                    {
                        "type": "error",
                        "text": (
                            "The host runtime changed since that message;"
                            " its file snapshot is unavailable. Messages can"
                            " still be rewound."
                            if is_unleashed()
                            else "The pod was recreated since that message;"
                            " its file snapshot is gone. Messages can still"
                            " be rewound."
                        ),
                    }
                )
                return
            stopped = self._stop_background_for_rewind()
            snap = point["snap"]
            rollback_succeeded = (
                rewind.rollback_host(snap["tree"], snap.get("nested", {}))
                if is_unleashed()
                else rewind.rollback(
                    self.container, snap["tree"], snap.get("nested", {})
                )
            )
            if not rollback_succeeded:
                text = (
                    "Could not restore the workspace files;"
                    " the conversation was left unchanged."
                )
                if stopped:
                    text += " Background work was stopped."
                self.push({"type": "error", "text": text})
                return
        text = self.session.rewind(key)
        if text is None:
            self.push(
                {
                    "type": "error",
                    "text": "That message can no longer be rewound.",
                }
            )
            return
        self.session.record_rewind_notice(request.get("mode") == "all")
        with self.inbox_ready:
            self.inbox = deque(
                item for item in self.inbox if item.get("kind") == "rewind"
            )
        self._truncate_event_log_at(key)
        self.push({"type": "history_rewind", "id": key, "content": text})
        self._persist_transcript()
        logger.info("Rewound session %s to before message %s", self.client_id, key)

    def _truncate_event_log_at(self, key: str):
        """Drop the persistent events from the chosen user message onward.

        The replayed history on a reconnect must show the rewound
        timeline, so the log is cut at the message's own event (its last
        occurrence: a queued message logs the queue pill first and the
        chat bubble second) and the `history_rewind` event is appended
        after the cut. An event evicted by the log's cap means everything
        still logged postdates the message, so the whole log goes.
        """
        with self.event_log_lock:
            cut = None
            for index, event in enumerate(self.event_log):
                if event.get("type") == "user_message" and event.get("id") == key:
                    cut = index
            if cut is None:
                self.event_log.clear()
            else:
                del self.event_log[cut:]
        store = getattr(self, "store", None)
        if store is not None:
            store.rewind_events(self.chat_id, key)

    def _run_turn(
        self, user_text: str, allegro: bool = False, rewind_info: dict | None = None
    ):
        self.busy.set()
        store = getattr(self, "store", None)
        if store is not None:
            store.begin_turn(self.chat_id)
        self.push({"type": "busy"}, persistent=False)
        interaction.register_responder(self._answer_question)
        try:
            self.session.set_allegro(allegro)
            self.session.run_turn(user_text, rewind=rewind_info)
        except Exception:
            logger.exception("Turn failed for session %s", self.client_id)
            self.push(
                {"type": "error", "text": "The task failed unexpectedly. Please retry."}
            )
        finally:
            self.release_pending_question()
            interaction.unregister_responder()
            self.busy.clear()
            self._persist_transcript()
            if store is not None:
                store.end_turn(self.chat_id)
            self.push({"type": "ready"}, persistent=False)


def _app_version() -> str:
    """The running syna-agent version for the UI's logo tag.

    A source checkout uses the checked-out ``pyproject.toml`` so rebasing a
    branch without reinstalling the editable package still shows the
    branch's version. Installed packages use their distribution metadata.
    """
    try:
        project_root = get_project_root()
        pyproject = project_root / "pyproject.toml"
        if pyproject.is_file() and (project_root / "src" / "syna").is_dir():
            document = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            version = document.get("project", {}).get("version")
            if isinstance(version, str) and version:
                return version
    except Exception:
        logger.debug("Could not read source version", exc_info=True)
    try:
        return importlib.metadata.version("syna-agent")
    except importlib.metadata.PackageNotFoundError:
        return ""


def _sanitize_client_id(client_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", client_id)[:64]
    return cleaned or uuid.uuid4().hex


def _maybe_auto_title(record: SessionRecord, content: str) -> str | None:
    """Apply the first-message session name and broadcast the change."""
    if record.store is None:
        return None
    title = record.store.auto_title(record.chat_id, content)
    if title is not None:
        record.push({"type": "session_title", "title": title}, persistent=False)
    return title


def _inbox_item_from_message(data: dict) -> dict | None:
    """Translate a websocket message event into an inbox item.

    The Allegro flag is captured here, at enqueue time: the worker later
    samples it when dequeuing, so a turn always runs with the mode the
    user saw when the message left the composer. The client-generated id
    rides along so queue pills and chat bubbles can be matched per
    message. Empty content yields None and must not enqueue anything.
    """
    content = str(data.get("content", "")).strip()
    if not content:
        return None
    return {
        "kind": "message",
        "id": str(data.get("id", "")) or uuid.uuid4().hex,
        "content": content,
        "allegro": bool(data.get("allegro")),
    }


def get_or_create_session(client_id: str) -> SessionRecord:
    """Return the active chat runtime for a client, creating it on first use."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    with _registry_lock:
        record = _sessions.get(client_id)
        if record is not None:
            record.touch()
            return record
        chat = store.get_active_chat(client_id)
        if chat is None:
            chat = store.create_chat(client_id, DEFAULT_CHAT_TITLE)
        logger.info(
            "Creating chat runtime for client %s chat %s",
            client_id,
            chat["chat_id"],
        )
        record = SessionRecord(client_id, chat["chat_id"], store=store)
        _sessions[client_id] = record
        record.touch()
        return record


def _stop_runtime_for_switch(record: SessionRecord) -> None:
    """Drain and retire a chat runtime before its pod is replaced."""
    record.request_switch_stop()
    deadline = time.time() + 60 * 60
    while (
        record.busy.is_set() or getattr(record, "container_starting", False)
    ) and time.time() < deadline:
        time.sleep(0.05)
    record.teardown()
    record.worker.join(timeout=30)


def _switch_to_chat(client_id: str, target_chat_id: str) -> SessionRecord:
    """Replace a client's active runtime with a fresh pod for target."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    with _switch_lock_for(client_id):
        chat = store.get_chat(client_id, target_chat_id)
        if chat is None:
            raise KeyError("Unknown chat.")
        current = _sessions.get(client_id)
        if current is not None and current.chat_id == target_chat_id:
            current.touch()
            return current
        store.set_active_chat(client_id, target_chat_id)
        if current is not None:
            logger.info(
                "Switching client %s from chat %s to %s",
                client_id,
                current.chat_id,
                target_chat_id,
            )
            _stop_runtime_for_switch(current)
            with _registry_lock:
                if _sessions.get(client_id) is current:
                    _sessions.pop(client_id, None)
        record = SessionRecord(client_id, target_chat_id, store=store)
        with _registry_lock:
            _sessions[client_id] = record
            record.touch()
        return record


async def switch_to_chat(client_id: str, target_chat_id: str) -> SessionRecord:
    """Run a chat switch off the event loop."""
    return await asyncio.to_thread(_switch_to_chat, client_id, target_chat_id)


def shutdown_all_sessions():
    """Request teardown of every live session."""
    with _registry_lock:
        records = list(_sessions.values())
    for record in records:
        record.teardown()
    for record in records:
        record.worker.join(timeout=10)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        interrupted = await asyncio.to_thread(
            get_session_store().recover_interrupted_turns
        )
        if interrupted:
            logger.warning(
                "Marked %d interrupted chat turn(s) from the previous process.",
                len(interrupted),
            )
    except Exception:
        logger.exception("Could not reconcile chat turns at startup")
    yield
    await asyncio.to_thread(shutdown_all_sessions)


app = FastAPI(lifespan=lifespan)


def _server_port() -> int:
    """The loopback port the web UI is served on."""
    return int(config.get("server_port", 8000))


# Cross-origin access is pinned to this server's own UI origin: a page
# served from any other local port is a different application and must
# not be able to fetch the HTML shell (which embeds the auth token) or
# open the WebSocket.
TRUSTED_ORIGINS = [
    f"http://{host}:{_server_port()}" for host in ("127.0.0.1", "localhost", "[::1]")
]
if REMOTE_ACCESS is not None:
    TRUSTED_ORIGINS.append(REMOTE_ACCESS.origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=TRUSTED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount(
    "/vendor",
    StaticFiles(directory=str(asset_path("vendor"))),
    name="vendor",
)

# Per-process token required on /api endpoints and the WebSocket. Set by
# main() for real server runs; left unset in embedded use and tests, which
# disables the checks below entirely.
AUTH_TOKEN: str | None = None
AUTH_HEADER = "X-Syna-Token"
AUTH_QUERY = "token"


def request_token(request: Request) -> str:
    """The client's token from the header or, for direct links, the query."""
    return request.headers.get(AUTH_HEADER) or request.query_params.get(AUTH_QUERY, "")


def _loopback_binding() -> bool:
    """Whether the server listens on a loopback interface.

    Host-header validation only makes sense then: bound to 0.0.0.0, the
    Host header legitimately varies with the LAN address used to connect.
    """
    host = str(config.get("server_host", "127.0.0.1"))
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


HOST_HEADER_PATTERN = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$")


def _host_header_allowed(host_header: str) -> bool:
    """Whether a request's Host header names this server's own address.

    A DNS-rebound page's requests carry the attacker's domain as Host,
    so anything but the configured loopback binding or the configured
    remote origin is refused.
    """
    if not host_header:
        return False
    if REMOTE_ACCESS is not None and REMOTE_ACCESS.is_remote_host(host_header):
        return True
    if not _loopback_binding():
        return True
    return bool(HOST_HEADER_PATTERN.match(host_header.lower()))


def _remote_owner_allowed(host_header: str, login_header: str) -> bool:
    """Whether a request to the remote origin carries the allowed identity.

    Tailscale Serve injects Tailscale-User-Login after stripping any
    client-supplied value. Requests to the loopback address stay local
    and do not need the header.
    """
    if REMOTE_ACCESS is None or not REMOTE_ACCESS.is_remote_host(host_header):
        return True
    if not REMOTE_ACCESS.requires_identity():
        return True
    return REMOTE_ACCESS.is_owner(login_header)


def _is_local_origin(origin: str) -> bool:
    """Whether an Origin header names this server's own UI origin.

    Pinned to the configured port, unlike the old any-loopback-port
    regex: another local port hosts some other application, whose pages
    must not read the token-embedding HTML shell or reach the WebSocket.
    The optional Tailscale Serve origin is pinned to its exact hostname.
    """
    if not origin:
        return True
    normalized = origin.lower()
    if normalized in TRUSTED_ORIGINS:
        return True
    return REMOTE_ACCESS is not None and normalized == REMOTE_ACCESS.origin


@app.middleware("http")
async def enforce_local_origin(request: Request, call_next):
    """Reject requests that did not come from the trusted local UI.

    With a token in force: the Host header must name the server's own
    loopback address or configured Tailscale Serve origin, and /api and
    /setup endpoints must present the token (header or query: query
    because <img> and download links cannot set headers). A request to
    the remote origin must also present the owner's Tailscale identity
    header. Static assets, the HTML shell, and the setup wizard page stay
    open so the page can bootstrap and learn the token.
    """
    if AUTH_TOKEN:
        host_header = request.headers.get("host", "")
        if not _host_header_allowed(host_header):
            return JSONResponse(
                status_code=403, content={"detail": "Untrusted Host header."}
            )
        if not _remote_owner_allowed(
            host_header, request.headers.get("tailscale-user-login", "")
        ):
            return JSONResponse(
                status_code=403,
                content={"detail": "Tailscale identity is not allowed."},
            )
        needs_token = request.url.path.startswith("/api/") or (
            request.url.path.startswith("/setup/") and len(request.url.path) > 7
        )
        if needs_token and request_token(request) != AUTH_TOKEN:
            return JSONResponse(
                status_code=401,
                content={"detail": "Missing or invalid session token."},
            )
    if request.url.path == "/" and setup.setup_incomplete():
        return RedirectResponse("/setup")
    return await call_next(request)


@app.get("/health")
def health():
    """Liveness probe for external monitors and the wrapping app."""
    return {"status": "ok"}


@app.get("/")
def index():
    """Serve the chat GUI with runtime settings injected.

    The config payload escapes `</` so no injected value can close the
    script tag early; AUTH_TOKEN is url-safe anyway, but the config
    shape is user-editable."""
    html = _ui_html("chat.html")
    gui_config = {
        "max_visible_tool_calls": config.get("max_visible_tool_calls", 3),
        "voice": speech.client_configuration(speech_settings, config),
        "auth_token": AUTH_TOKEN,
        "version": _app_version(),
        "unleashed": is_unleashed(),
    }
    payload = json.dumps(gui_config).replace("</", "<\\/")
    script = f"<script>window.SYNA_CONFIG = {payload};</script>"
    return HTMLResponse(html.replace("</head>", script + "</head>"))


@app.get("/setup")
def setup_page():
    """Serve the first-run setup wizard; redirect to chat when done."""
    if not setup.setup_incomplete():
        return RedirectResponse("/")
    html = _ui_html("setup.html")
    gui_config = {
        "auth_token": AUTH_TOKEN,
        "issues_url": setup.ISSUES_URL,
        "initial_config": setup.config_status(),
        "providers": setup.PROVIDERS,
        "unleashed": is_unleashed(),
    }
    payload = json.dumps(gui_config).replace("</", "<\\/")
    script = f"<script>window.SYNA_CONFIG = {payload};</script>"
    return HTMLResponse(html.replace("</head>", script + "</head>"))


class SetupConfigRequest(BaseModel):
    """The provider settings the wizard collects."""

    provider: str
    base_url: str | None = None
    api_key: str = ""
    model: str
    stt_model: str | None = None
    tts_model: str | None = None
    tts_voice: str | None = None
    image_model: str | None = None
    thinking_effort: str | None = None


@app.post("/setup/api/config")
async def save_setup_config(request: SetupConfigRequest):
    """Validate and write the provider settings into the data home .env."""
    stored_key = (
        dotenv_values(get_data_home() / ".env").get("OPENROUTER_API_KEY") or ""
    ).strip()
    if request.provider == "custom":
        if not request.base_url or not request.base_url.startswith(
            ("http://", "https://")
        ):
            raise HTTPException(
                status_code=400,
                detail="A valid endpoint URL is required for a custom provider.",
            )
        base_url = request.base_url.rstrip("/")
    elif request.provider in setup.PROVIDERS:
        preset = setup.PROVIDERS[request.provider]
        base_url = preset["base_url"]
        submitted_key = request.api_key.strip()
        if setup.submitted_key_is_mask(submitted_key, stored_key):
            # The masked placeholder means "keep the stored key"; the
            # stored one satisfies the key requirement.
            submitted_key = ""
        if preset["needs_key"] and not submitted_key and not stored_key:
            raise HTTPException(
                status_code=400,
                detail=f"An API key is required for {preset['name']}.",
            )
        key_prefix = preset.get("key_prefix", "")
        if key_prefix and submitted_key and not submitted_key.startswith(key_prefix):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"That does not look like a {preset['name']} key"
                    f" ({preset['name']} keys start with {key_prefix})."
                    " Paste the full key, without extra text."
                ),
            )
    else:
        raise HTTPException(status_code=400, detail="Unknown provider.")
    if not request.model.strip():
        raise HTTPException(status_code=400, detail="A model name is required.")

    env_updates = {
        "MODEL": request.model.strip(),
        "BASE_URL": base_url,
    }
    submitted_key = request.api_key.strip()
    if setup.submitted_key_is_mask(submitted_key, stored_key):
        # The masked placeholder round-tripped unchanged: keep the
        # stored key instead of writing the mask into .env.
        submitted_key = ""
    if submitted_key:
        env_updates["OPENROUTER_API_KEY"] = submitted_key
    if request.stt_model:
        env_updates["STT_MODEL"] = request.stt_model.strip()
    if request.tts_model:
        env_updates["TTS_MODEL"] = request.tts_model.strip()
    if request.tts_voice:
        env_updates["TTS_VOICE"] = request.tts_voice.strip()
    if request.image_model:
        env_updates["IMAGE_MODEL"] = request.image_model.strip()
    if request.thinking_effort:
        env_updates["THINKING_EFFORT"] = request.thinking_effort.strip()

    env_path = await asyncio.to_thread(setup.write_env_file, env_updates)
    logger.info("Setup wrote %s", env_path)
    return {"status": "ok", "path": str(env_path)}


@app.get("/setup/api/detect")
def setup_detect():
    """Dependency status for the wizard's dependency steps."""
    return setup.detect_all()


@app.post("/setup/api/install/{dependency}")
async def setup_install(dependency: str):
    """Try to one dependency install; report the outcome as data.

    Installers run blocking subprocesses for up to minutes; they run on
    a worker thread so the event loop keeps serving other sessions.
    """
    installers = {"podman": setup.install_podman, "docker": setup.install_docker}
    if dependency == "wsl":
        found, tail, reboot = await asyncio.to_thread(setup.install_wsl)
        return {
            "status": "reboot_required" if reboot else ("ok" if found else "failed"),
            "log": tail,
        }
    if dependency not in installers:
        raise HTTPException(status_code=404, detail="Unknown dependency.")
    found, tail = await asyncio.to_thread(installers[dependency])
    return {"status": "ok" if found else "failed", "log": tail}


@app.post("/setup/api/sanity")
async def setup_sanity():
    """Run the closing sanity check: engine + one-token chat completion.

    The check brings the engine up and makes a network call; it runs on
    a worker thread to keep the event loop responsive.
    """
    return await asyncio.to_thread(setup.sanity_check)


@app.post("/api/upload/{client_id}")
async def upload_file(client_id: str, file: UploadFile, dest: str | None = None):
    """Store an uploaded file on the host and copy it into the pod."""
    record = get_or_create_session(client_id)
    safe_name = Path(file.filename or "upload.bin").name
    destination = dest or (
        str(session_storage_path(record.session.runtime_key, "uploads"))
        if is_unleashed()
        else config.get("upload_dest", "/home/user/uploads")
    )
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=413,
            detail="That file is too large to upload through the chat UI.",
        )
    try:
        contents = await file.read()
        if is_unleashed():
            host_destination = resolve_workspace_path(destination)
            # Uploads are a workspace-confined operation: a dest
            # pointing outside the launch directory (absolute path or
            # ../) is refused instead of written anywhere on the host.
            host_destination.relative_to(workspace_root())
            await asyncio.to_thread(host_destination.mkdir, parents=True, exist_ok=True)
            local_path = host_destination / safe_name
            await asyncio.to_thread(local_path.write_bytes, contents)
            uploaded_path = str(local_path)
        else:
            # A cold container start blocks up to two minutes; keep it
            # off the event loop so the rest of the server stays live.
            await asyncio.to_thread(record.wait_for_container)
            with tempfile.TemporaryDirectory(prefix="syna-upload-") as temp_dir:
                local_path = Path(temp_dir, safe_name)
                await asyncio.to_thread(local_path.write_bytes, contents)
                await asyncio.to_thread(
                    record.container.copy_to, str(local_path), destination
                )
            uploaded_path = f"{destination.rstrip('/')}/{safe_name}"
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="Upload destination must stay inside the workspace.",
        ) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Upload failed for session %s", client_id)
        raise HTTPException(status_code=502, detail=f"Upload failed: {exc}") from exc
    record.push({"type": "file_sent", "name": safe_name, "dest": destination})
    record.session.notify_file_upload(safe_name, uploaded_path)
    return {"status": "ok", "name": safe_name, "dest": destination}


def _public_chat(chat: dict, active_chat_id: str | None = None) -> dict:
    """Serialize the safe chat metadata sent to the browser."""
    result = {
        "id": chat["chat_id"],
        "chat_id": chat["chat_id"],
        "title": chat["title"],
        "created_at": chat["created_at"],
        "updated_at": chat["updated_at"],
        "active": (chat["chat_id"] == active_chat_id)
        if active_chat_id is not None
        else bool(chat.get("active")),
    }
    return result


def _delete_chat_sync(client_id: str, chat_id: str) -> tuple[dict | None, str | None]:
    """Delete one chat, its pod, and its volumes, then keep a live chat."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    with _switch_lock_for(client_id):
        existing = store.get_chat(client_id, chat_id)
        if existing is None:
            return None, None
        with _registry_lock:
            current = _sessions.get(client_id)
        if current is not None and current.chat_id == chat_id:
            _stop_runtime_for_switch(current)
            with _registry_lock:
                if _sessions.get(client_id) is current:
                    _sessions.pop(client_id, None)
        removed = store.delete_chat(client_id, chat_id)
        if removed is None:
            return None, None
        for name in (
            removed.get("workspace_volume"),
            removed.get("state_volume"),
            removed.get("uploads_volume"),
        ):
            if name:
                remove_volume(name)
        active = store.get_active_chat(client_id)
        if active is None:
            active = store.create_chat(client_id, DEFAULT_CHAT_TITLE)
        next_id = active["chat_id"]
        with _registry_lock:
            if (
                _sessions.get(client_id) is None
                and current
                and current.chat_id == chat_id
            ):
                _sessions[client_id] = SessionRecord(client_id, next_id, store=store)
        return removed, next_id


@app.get("/api/sessions/{client_id}/chats")
async def list_sessions(client_id: str):
    """List the client's persistent chats."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    store.ensure_client(client_id)
    chats = store.list_chats(client_id)
    active = store.ensure_client(client_id).get("active_chat_id")
    return {
        "active_chat_id": active,
        "chats": [_public_chat(chat, active) for chat in chats],
    }


@app.post("/api/sessions/{client_id}/chats")
async def create_session(client_id: str, request: Request):
    """Create a chat and select it through the normal switch path."""
    client_id = _sanitize_client_id(client_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    store = get_session_store()
    command_id = str(body.get("command_id") or "")
    cached = store.command_result(client_id, command_id)
    if cached is not None:
        return cached
    title = str(body.get("title") or DEFAULT_CHAT_TITLE).strip() or DEFAULT_CHAT_TITLE
    chat = store.create_chat(client_id, title, select=False)
    try:
        await switch_to_chat(client_id, chat["chat_id"])
    except Exception as exc:
        logger.exception("Could not activate newly created chat %s", chat["chat_id"])
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    response = {
        "status": "ok",
        "chat": _public_chat(chat, chat["chat_id"]),
        "active_chat_id": chat["chat_id"],
    }
    store.record_command(client_id, command_id, response)
    return response


@app.get("/api/sessions/{client_id}/chats/{chat_id}")
async def get_session_snapshot(client_id: str, chat_id: str):
    """Return one chat's snapshot for immediate display before a switch."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    chat = store.get_chat(client_id, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Unknown chat.")
    active = store.get_active_chat(client_id)
    with _registry_lock:
        runtime = _sessions.get(client_id)
    history = store.load_events(chat_id)
    frozen = store.list_frozen(chat_id)
    return {
        "chat": _public_chat(chat, active["chat_id"] if active else None),
        "active_chat_id": active["chat_id"] if active else None,
        "history": history,
        "frozen": frozen,
        "busy": bool(runtime and runtime.chat_id == chat_id and runtime.busy.is_set()),
        "starting": bool(
            runtime
            and runtime.chat_id == chat_id
            and getattr(runtime, "container_starting", False)
        ),
    }


@app.patch("/api/sessions/{client_id}/chats/{chat_id}")
async def rename_session(client_id: str, chat_id: str, request: Request):
    """Rename a chat; this also prevents later automatic naming."""
    client_id = _sanitize_client_id(client_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    title = str(body.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="A title is required.")
    store = get_session_store()
    if not store.rename_chat(client_id, chat_id, title):
        raise HTTPException(status_code=404, detail="Unknown chat.")
    chat = store.get_chat(client_id, chat_id)
    return {"status": "ok", "chat": _public_chat(chat)}  # type: ignore[arg-type]


@app.delete("/api/sessions/{client_id}/chats/{chat_id}")
async def delete_session(client_id: str, chat_id: str):
    """Delete a chat and everything it owns."""
    client_id = _sanitize_client_id(client_id)
    removed, next_id = await asyncio.to_thread(_delete_chat_sync, client_id, chat_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="Unknown chat.")
    store = get_session_store()
    active = store.get_active_chat(client_id)
    return {
        "status": "ok",
        "deleted": removed["chat_id"],
        "active_chat_id": active["chat_id"] if active else next_id,
    }


@app.post("/api/sessions/{client_id}/chats/{chat_id}/activate")
async def activate_session(client_id: str, chat_id: str):
    """Switch to an existing chat."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    if store.get_chat(client_id, chat_id) is None:
        raise HTTPException(status_code=404, detail="Unknown chat.")
    record = await switch_to_chat(client_id, chat_id)
    active = store.get_chat(client_id, record.chat_id)
    return {
        "status": "ok",
        "active_chat_id": record.chat_id,
        "chat": _public_chat(active, record.chat_id) if active else None,
    }


@app.post("/api/sessions/{client_id}/tab/acquire")
async def acquire_tab(client_id: str, request: Request):
    """Return whether this tab may become the interactive client tab."""
    client_id = _sanitize_client_id(client_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    tab_id = str(body.get("tab_id") or "")
    active = _acquire_tab_lease(client_id, tab_id, takeover=False)
    return {"active": active, "tab_id": tab_id}


@app.post("/api/sessions/{client_id}/tab/takeover")
async def takeover_tab(client_id: str, request: Request):
    """Take the interactive lease from another tab of the same client."""
    client_id = _sanitize_client_id(client_id)
    try:
        body = await request.json()
    except Exception:
        body = {}
    tab_id = str(body.get("tab_id") or "")
    if not tab_id:
        raise HTTPException(status_code=400, detail="A tab id is required.")
    _acquire_tab_lease(client_id, tab_id, takeover=True)
    return {"active": True, "tab_id": tab_id}


@app.post("/api/new-chat/{client_id}")
async def new_chat(client_id: str):
    """Create a fresh chat and switch to it (legacy route)."""
    client_id = _sanitize_client_id(client_id)
    store = get_session_store()
    chat = store.create_chat(client_id, DEFAULT_CHAT_TITLE, select=False)
    await switch_to_chat(client_id, chat["chat_id"])
    return {"status": "ok", "chat": _public_chat(chat, chat["chat_id"])}


def _route_rewind(record: SessionRecord, key: str, mode: str):
    """Route a client's rewind request.

    While a turn is busy the request takes the stop button's path -
    cancel the turn, release a pending question, and park the rewind so
    the worker executes it when the stop has taken effect. While idle it
    is enqueued as a rewind inbox item, so it runs strictly between
    turns instead of racing one.
    """
    if record.busy.is_set():
        record.session.cancel()
        record.release_pending_question()
        record.pending_rewind = {"id": key, "mode": mode}
    else:
        record.enqueue_message({"kind": "rewind", "id": key, "mode": mode})


@app.get("/api/files/{client_id}/{token}")
def download_file(client_id: str, token: str):
    """Stream a previously shared file to the client."""
    record = _sessions.get(client_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unknown session.")
    info = record.shared.get(token)
    if info is None:
        raise HTTPException(status_code=404, detail="Unknown file.")
    return FileResponse(info["path"], filename=info["name"])


@app.get("/api/background/{client_id}/process/{process_id}/output")
def background_process_output(
    client_id: str,
    process_id: str,
    stdout_offset: int = 0,
    stderr_offset: int = 0,
):
    """Incremental stdout/stderr chunks for the process viewer modal.

    The client polls with the byte offsets it has already shown and
    receives base64 chunks beyond them plus the current sizes and the
    process state. Tail runs before the size probe on purpose: the size
    then covers exactly the bytes delivered, so no chunk is ever
    duplicated on the next poll. Base64 keeps the chunk framing intact
    whatever the process prints.
    """
    record = _sessions.get(client_id)
    if record is None or (record.container is None and not is_unleashed()):
        raise HTTPException(status_code=404, detail="Unknown session.")
    registry = record.background_registry()
    with registry.lock:
        proc = registry.processes.get(process_id)
    if proc is None:
        raise HTTPException(status_code=404, detail="Unknown process.")
    if is_unleashed():
        try:
            stdout = Path(proc.dir, "stdout")
            stderr = Path(proc.dir, "stderr")
            with stdout.open("rb") as source:
                source.seek(max(0, stdout_offset))
                stdout_bytes = source.read()
            with stderr.open("rb") as source:
                source.seek(max(0, stderr_offset))
                stderr_bytes = source.read()
        except OSError as exc:
            raise HTTPException(
                status_code=404, detail="Process output is unavailable."
            ) from exc
        return {
            "state": proc.state,
            "exit_code": proc.exit_code,
            "killed_by": proc.killed_by,
            "stdout_size": stdout.stat().st_size,
            "stderr_size": stderr.stat().st_size,
            "stdout_b64": base64.b64encode(stdout_bytes).decode("ascii"),
            "stderr_b64": base64.b64encode(stderr_bytes).decode("ascii"),
        }
    dir_q = shlex.quote(proc.dir)
    script = "\n".join(
        [
            f"dir={dir_q}",
            f'tail -c +{max(0, stdout_offset) + 1} "$dir/stdout" 2>/dev/null | base64 -w0 || true',
            "printf '\\n'",
            'printf \'%s\\n\' "$(wc -c < "$dir/stdout" 2>/dev/null || echo 0)"',
            f'tail -c +{max(0, stderr_offset) + 1} "$dir/stderr" 2>/dev/null | base64 -w0 || true',
            "printf '\\n'",
            'printf \'%s\\n\' "$(wc -c < "$dir/stderr" 2>/dev/null || echo 0)"',
        ]
    )
    try:
        view = processes.pod_exec(record.container, ["bash", "-c", script])
    except Exception as exc:
        logger.exception("Process output read failed for '%s'", process_id)
        raise HTTPException(
            status_code=502, detail=f"Could not read the process output: {exc}"
        ) from exc
    lines = view.split("\n")
    padded = (lines + ["", "", "", ""])[:4]
    stdout_b64, stdout_size, stderr_b64, stderr_size = (line.strip() for line in padded)
    return {
        "state": proc.state,
        "exit_code": proc.exit_code,
        "killed_by": proc.killed_by,
        "stdout_size": int(stdout_size or 0),
        "stderr_size": int(stderr_size or 0),
        "stdout_b64": stdout_b64,
        "stderr_b64": stderr_b64,
    }


@app.get("/api/background/{client_id}/list")
def background_list(client_id: str):
    """Every registered background work record, oldest spawn first.

    Feeds the top-bar indicator and its list modal: the button is
    visible while at least one process or subagent is running, and the
    modal lists running work first, then finished work. A session whose
    pod is still starting has no work yet, so it answers with empty
    lists instead of an error the client's startup polls would log.
    """
    record = _sessions.get(client_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unknown session.")
    if record.container is None and not is_unleashed():
        return {"processes": [], "subagents": []}
    registry = record.background_registry()
    with registry.lock:
        process_rows = [
            {
                "name": proc.id,
                "state": proc.state,
                "started": proc.started,
                "runtime_s": (
                    None
                    if proc.finished_at is None
                    else processes._ended_runtime_s(proc)
                ),
                "command": proc.command,
                "exit_code": proc.exit_code,
            }
            for proc in sorted(registry.processes.values(), key=lambda p: p.started)
        ]
        subagent_rows = [
            {
                "name": sub.id,
                "state": sub.state,
                "started": sub.started,
                "runtime_s": (
                    None if sub.finished_at is None else processes._ended_runtime_s(sub)
                ),
                "goal": sub.goal,
                "level": sub.level,
                "end_reason": sub.end_reason,
                "stopped_by": sub.stopped_by,
            }
            for sub in sorted(registry.subagents.values(), key=lambda s: s.started)
        ]
    return {"processes": process_rows, "subagents": subagent_rows}


@app.get("/api/background/{client_id}/subagent/{subagent_id}/events")
def background_subagent_events(client_id: str, subagent_id: str):
    """The subagent viewer's history: goal, state, and streamed events."""
    record = _sessions.get(client_id)
    if record is None or (record.container is None and not is_unleashed()):
        raise HTTPException(status_code=404, detail="Unknown session.")
    registry = record.background_registry()
    with registry.lock:
        record_subagent = registry.subagents.get(subagent_id)
    if record_subagent is None:
        raise HTTPException(status_code=404, detail="Unknown subagent.")
    with record_subagent.events_lock:
        events = list(record_subagent.events)
    return {
        "id": subagent_id,
        "goal": record_subagent.goal,
        "level": record_subagent.level,
        "state": record_subagent.state,
        "end_reason": record_subagent.end_reason,
        "stopped_by": record_subagent.stopped_by,
        "events": events,
    }


@app.get("/api/image/{client_id}")
def serve_pod_image(client_id: str, path: str, download: bool = False):
    """Stream an image from the session pod for inline rendering.

    The client rewrites markdown image paths (e.g. from Syna's replies)
    to this endpoint. Only image files under /workspace are eligible;
    everything is copied out of the pod, so host files are unreachable.
    With `download` (the UI's per-image download button), the response
    carries a Content-Disposition attachment header.
    """
    record = _sessions.get(client_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Unknown session.")
    if is_unleashed():
        host_path = resolve_workspace_path(path)
        try:
            host_path.relative_to(workspace_root())
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail="Only images inside the host workspace can be displayed.",
            ) from exc
        if (
            not host_path.is_file()
            or host_path.suffix.lower() not in SERVED_IMAGE_EXTENSIONS
        ):
            raise HTTPException(
                status_code=400, detail="Only image files can be displayed."
            )
        return _prepare_image_copy(
            record, str(host_path), as_attachment=download, host_source=host_path
        )
    cleaned = normpath(path or "")
    extension = Path(cleaned).suffix.lower()
    if (
        not cleaned.startswith("/workspace/")
        or extension not in SERVED_IMAGE_EXTENSIONS
    ):
        raise HTTPException(
            status_code=400,
            detail="Only image files under /workspace can be displayed.",
        )
    return _prepare_image_copy(record, cleaned, as_attachment=download)


def _prepare_image_copy(
    record,
    pod_path: str,
    as_attachment: bool = False,
    host_source: Path | None = None,
) -> FileResponse:
    """Copy, normalize, and cache one pod image for serving.

    Sources larger than MAX_SERVE_BYTES are rejected outright. Sources
    that fit the 1024x1024 box and stay under RECOMPRESS_BYTES are served
    untouched (animated GIFs survive); everything else is downscaled into
    the box and converted to PNG. Each request gets its own copy, so a
    regenerated image at the same pod path is never served stale.
    """
    serve_dir = record.tmp_dir / "images"
    serve_dir.mkdir(exist_ok=True)
    token_dir = serve_dir / uuid.uuid4().hex
    token_dir.mkdir()
    source_name = host_source.name if host_source is not None else basename(pod_path)
    try:
        if host_source is not None:
            shutil.copy2(host_source, token_dir / source_name)
        else:
            pod_copy_from(record.container, pod_path, str(token_dir))
        source = token_dir / source_name
        if not source.is_file():
            raise FileNotFoundError(pod_path)
    except HTTPException:
        shutil.rmtree(token_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(token_dir, ignore_errors=True)
        message = str(exc).lower()
        if "404" in message or "no such file" in message:
            raise HTTPException(
                status_code=404,
                detail=(
                    "Image not found on the host."
                    if is_unleashed()
                    else "Image not found in the pod."
                ),
            ) from exc
        logger.exception("Image copy failed for session %s", record.client_id)
        raise HTTPException(
            status_code=502,
            detail=(
                f"Could not copy the image from the host: {exc}"
                if is_unleashed()
                else f"Could not copy the image from the pod: {exc}"
            ),
        ) from exc

    try:
        size = source.stat().st_size
        if size > MAX_SERVE_BYTES:
            raise HTTPException(
                status_code=413, detail="The image is too large to display."
            )
        if size <= RECOMPRESS_BYTES:
            with Image.open(source) as img:
                if not image_exceeds_box(img):
                    return _serve_image_copy(
                        record,
                        token_dir,
                        source,
                        _media_type_for(pod_path),
                        download_name=source_name if as_attachment else None,
                    )
    except HTTPException:
        shutil.rmtree(token_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(token_dir, ignore_errors=True)
        raise HTTPException(
            status_code=415, detail="Could not read the file as an image."
        ) from exc

    target = token_dir / "served.png"
    try:
        fit_image_to_box(source, target)
    except Exception as exc:
        shutil.rmtree(token_dir, ignore_errors=True)
        raise HTTPException(
            status_code=415, detail="Could not read the file as an image."
        ) from exc
    return _serve_image_copy(
        record,
        token_dir,
        target,
        "image/png",
        download_name=source_name if as_attachment else None,
    )


def _media_type_for(pod_path: str) -> str:
    """Map a validated pod image path to its response media type."""
    return SERVED_IMAGE_EXTENSIONS[Path(pod_path).suffix.lower()]


def _content_disposition(download_name: str) -> str:
    """Build a header-safe Content-Disposition attachment value.

    HTTP headers are latin-1 encoded by Starlette, so names carrying
    characters above U+00FF (CJK, Cyrillic, Greek, ...) would raise
    UnicodeEncodeError inside the response and break the download; those
    go into the RFC 5987 `filename*` form percent-encoded as UTF-8,
    which every modern browser prefers. Control characters and quotes
    are stripped in both forms: a pod filename the model controls must
    not reach the HTTP header layer unfiltered.
    """
    cleaned = "".join(
        character
        for character in download_name.replace('"', "").replace("\\", "")
        if character >= " " and character != chr(127)
    ).strip()
    if not cleaned:
        cleaned = "image.png"
    try:
        cleaned.encode("latin-1")
    except UnicodeEncodeError:
        encoded = quote(cleaned.encode("utf-8"))
        return f"attachment; filename=\"image.png\"; filename*=UTF-8''{encoded}"
    return f'attachment; filename="{cleaned}"'


def _serve_image_copy(
    record,
    token_dir: Path,
    file_path: Path,
    media_type: str,
    download_name: str | None = None,
) -> FileResponse:
    """Track a prepared copy for eviction and build its file response.

    The LRU cap bounds the temp footprint across history replays; the
    session tmp dir wipe on teardown removes whatever remains. When
    `download_name` is set the response is served as an attachment.
    """
    record.image_cache[uuid.uuid4().hex] = token_dir
    while len(record.image_cache) > IMAGE_CACHE_LIMIT:
        oldest_key = next(iter(record.image_cache))
        oldest_dir = record.image_cache.pop(oldest_key)
        shutil.rmtree(oldest_dir, ignore_errors=True)
    headers = {"Cache-Control": "no-store"}
    if download_name:
        headers["Content-Disposition"] = _content_disposition(download_name)
    return FileResponse(
        file_path,
        media_type=media_type,
        headers=headers,
    )


class SynthesisRequest(BaseModel):
    """Body of a speech synthesis request."""

    text: str


class SettingsUpdateRequest(BaseModel):
    """Payload for updating settings from the GUI."""

    env: dict[str, str]
    config: dict[str, Any]


# Config keys the settings modal may change. Anything else is refused:
# save_config merges whatever it is given, and keys like server_host or
# log_file are security-relevant (the former re-exposes the server to
# the network and disables the Host check).
SETTINGS_CONFIG_KEYS = frozenset(
    {
        "max_steps_per_turn",
        "command_timeout_s",
        "tool_call_timeout_s",
        "pod_memory_mb",
        "context_budget_tokens",
        "max_command_output_chars",
        "voice_enabled",
        "continuous_conversation",
        "image_generation_enabled",
        "checkpoints_enabled",
        "tool_permissions",
    }
)


@app.get("/api/settings")
def get_settings():
    """Return all current settings, recommended defaults, and provider presets."""
    env = dotenv_values(get_data_home() / ".env")
    runtime_cfg = load_config()
    current_base = (env.get("BASE_URL") or "").strip()
    detected_provider = "openrouter"
    if current_base:
        for p_key, p_val in setup.PROVIDERS.items():
            if p_val["base_url"].rstrip("/") == current_base.rstrip("/"):
                detected_provider = p_key
                break
        else:
            detected_provider = "custom"
    provider_preset = setup.PROVIDERS.get(detected_provider)
    defaults = {
        "provider": "openrouter",
        "api_key": "",
        "base_url": (
            provider_preset["base_url"]
            if provider_preset
            else "https://openrouter.ai/api/v1"
        ),
        "model": provider_preset["model"] if provider_preset else DEFAULT_MODEL,
        "thinking_effort": (
            DEFAULT_VERCEL_THINKING_EFFORT
            if detected_provider == "vercel"
            else "medium"
        ),
        "verifier_model": "",
        "verifier_model_effort": "high",
        "stt_model": DEFAULT_STT_MODEL,
        "tts_model": DEFAULT_TTS_MODEL,
        "tts_voice": DEFAULT_TTS_VOICE,
        "speech_language": "en",
        "image_model": DEFAULT_IMAGE_MODEL,
        "max_steps_per_turn": 100,
        "command_timeout_s": 50,
        "tool_call_timeout_s": 60,
        "pod_memory_mb": 8192,
        "context_budget_tokens": DEFAULT_CONTEXT_BUDGET_TOKENS,
        "max_command_output_chars": None,
        "voice_enabled": DEFAULT_VOICE_ENABLED,
        "continuous_conversation": DEFAULT_CONTINUOUS_CONVERSATION,
        "image_generation_enabled": DEFAULT_IMAGE_GENERATION_ENABLED,
        "checkpoints_enabled": False,
        "tool_permissions": dict(DEFAULT_TOOL_PERMISSIONS),
    }

    return {
        "env": {
            "provider": detected_provider,
            "api_key": setup.mask_api_key(
                (env.get("OPENROUTER_API_KEY") or "").strip()
            ),
            "base_url": current_base,
            "model": (env.get("MODEL") or "").strip(),
            "thinking_effort": (env.get("THINKING_EFFORT") or "").strip()
            or defaults["thinking_effort"],
            "verifier_model": (env.get("VERIFIER_MODEL") or "").strip(),
            "verifier_model_effort": (env.get("VERIFIER_MODEL_EFFORT") or "").strip()
            or defaults["verifier_model_effort"],
            "stt_model": (env.get("STT_MODEL") or "").strip(),
            "tts_model": (env.get("TTS_MODEL") or "").strip(),
            "tts_voice": (env.get("TTS_VOICE") or "").strip() or defaults["tts_voice"],
            "speech_language": (env.get("SPEECH_LANGUAGE") or "").strip()
            or defaults["speech_language"],
            "image_model": (env.get("IMAGE_MODEL") or "").strip(),
        },
        "config": {
            "max_steps_per_turn": runtime_cfg.get(
                "max_steps_per_turn", defaults["max_steps_per_turn"]
            ),
            "command_timeout_s": runtime_cfg.get(
                "command_timeout_s", defaults["command_timeout_s"]
            ),
            "tool_call_timeout_s": runtime_cfg.get(
                "tool_call_timeout_s", defaults["tool_call_timeout_s"]
            ),
            "pod_memory_mb": runtime_cfg.get(
                "pod_memory_mb", defaults["pod_memory_mb"]
            ),
            "context_budget_tokens": runtime_cfg.get(
                "context_budget_tokens", defaults["context_budget_tokens"]
            ),
            "max_command_output_chars": runtime_cfg.get(
                "max_command_output_chars", defaults["max_command_output_chars"]
            ),
            "voice_enabled": runtime_cfg.get(
                "voice_enabled", defaults["voice_enabled"]
            ),
            "continuous_conversation": runtime_cfg.get(
                "continuous_conversation",
                defaults["continuous_conversation"],
            ),
            "image_generation_enabled": runtime_cfg.get(
                "image_generation_enabled",
                defaults["image_generation_enabled"],
            ),
            "checkpoints_enabled": (
                False
                if is_unleashed()
                else runtime_cfg.get(
                    "checkpoints_enabled",
                    defaults["checkpoints_enabled"],
                )
            ),
            "tool_permissions": load_tool_permissions(),
        },
        "defaults": defaults,
        "providers": setup.PROVIDERS,
        "permission_tools": [
            {
                "name": name,
                "label": ACTION_TOOL_LABELS[name],
                "description": ACTION_TOOL_DESCRIPTIONS[name],
            }
            for name in DEFAULT_TOOL_PERMISSIONS
        ],
    }


@app.post("/api/settings")
async def save_settings(request: SettingsUpdateRequest):
    """Save updated .env and config.json settings and schedule a server restart."""
    from .config import save_config

    env_data = request.env
    config_updates = dict(request.config)
    unknown_keys = sorted(set(config_updates) - SETTINGS_CONFIG_KEYS)
    if unknown_keys:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown or disallowed config keys: {', '.join(unknown_keys)}.",
        )
    if "max_command_output_chars" in config_updates:
        limit = config_updates["max_command_output_chars"]
        if limit is not None and not (
            isinstance(limit, (int, float))
            and not isinstance(limit, bool)
            and math.isfinite(limit)
            and limit > 0
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "max_command_output_chars must be a positive number or"
                    " null (auto: a fraction of the model's context window)."
                ),
            )
    if is_unleashed() and config_updates.get("checkpoints_enabled"):
        raise HTTPException(
            status_code=400,
            detail=(
                "Checkpoints are unavailable while running unleashed:"
                " a workspace rewind would revert and delete files across"
                " the launch directory."
            ),
        )
    if "tool_permissions" in config_updates:
        try:
            config_updates["tool_permissions"] = normalize_tool_permissions(
                config_updates["tool_permissions"]
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    env_updates = {}
    if "api_key" in env_data:
        api_key = env_data["api_key"].strip()
        stored_key = (
            dotenv_values(get_data_home() / ".env").get("OPENROUTER_API_KEY") or ""
        ).strip()
        # Only the stored key's exact mask means "keep it"; anything
        # else (including a new key that happens to contain an ellipsis)
        # is written and validated by the caller's expectations.
        if not setup.submitted_key_is_mask(api_key, stored_key):
            env_updates["OPENROUTER_API_KEY"] = api_key
    if "base_url" in env_data:
        env_updates["BASE_URL"] = env_data["base_url"].strip()
    if "model" in env_data:
        env_updates["MODEL"] = env_data["model"].strip()
    if "thinking_effort" in env_data:
        env_updates["THINKING_EFFORT"] = env_data["thinking_effort"].strip()
    if "verifier_model" in env_data:
        env_updates["VERIFIER_MODEL"] = env_data["verifier_model"].strip()
    if "verifier_model_effort" in env_data:
        env_updates["VERIFIER_MODEL_EFFORT"] = env_data["verifier_model_effort"].strip()
    if "stt_model" in env_data:
        env_updates["STT_MODEL"] = env_data["stt_model"].strip()
    if "tts_model" in env_data:
        env_updates["TTS_MODEL"] = env_data["tts_model"].strip()
    if "tts_voice" in env_data:
        env_updates["TTS_VOICE"] = env_data["tts_voice"].strip()
    if "speech_language" in env_data:
        env_updates["SPEECH_LANGUAGE"] = env_data["speech_language"].strip()
    if "image_model" in env_data:
        env_updates["IMAGE_MODEL"] = env_data["image_model"].strip()

    # Disk writes and browser teardown are blocking; run them off the
    # event loop so other sessions' WebSockets stay live.
    await asyncio.to_thread(setup.write_env_file, env_updates)

    if config_updates:
        await asyncio.to_thread(save_config, config_updates)

    load_config.cache_clear()
    global speech_settings, config
    config = load_config()
    speech_settings = speech.load_speech_settings()
    await asyncio.to_thread(_reset_browser)
    _spawn_restart()
    return {"status": "ok", "restarting": True}


def _restart_argv() -> list[str]:
    """Build the argv that re-executes the server after a settings save.

    Delegates to the shared relaunch builder with the server entry point.
    """
    argv = selfupdate.relaunch_argv(SERVER_ENTRY_POINT)
    if is_unleashed() and "--unleashed" not in argv:
        argv.append("--unleashed")
    return argv


def _delayed_restart():
    """Re-execute the server after a settings save.

    The restart is a settings reload, not a launch: the env kill switch
    keeps it from triggering the self-update flow, which would turn a
    settings save into an unexpected upgrade and could leave the web UI
    dead if the upgrade failed.
    """
    time.sleep(0.6)
    with suppress(Exception):
        shutdown_all_sessions()
    os.environ[AUTO_UPDATE_ENV] = "1"
    argv = _restart_argv()
    get_logger().info("Restarting server with: %s", argv)
    print(f"Restarting server with: {' '.join(argv)}", file=sys.stderr, flush=True)
    try:
        os.execv(argv[0], argv)
    except OSError as exc:
        get_logger().exception("Failed to restart the server with %s", argv)
        print(
            f"Failed to restart the server with {' '.join(argv)}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        raise


def _spawn_restart() -> None:
    threading.Thread(target=_delayed_restart, daemon=True).start()


@app.post("/api/speech/transcribe")
async def transcribe_speech(file: UploadFile):
    """Transcribe a recorded voice clip into text."""
    audio_format = speech.audio_format_for(file.content_type)
    if audio_format is None:
        raise HTTPException(
            status_code=415, detail=f"Unsupported audio type: {file.content_type}"
        )
    audio_bytes = await file.read()
    try:
        text = await asyncio.to_thread(
            speech.transcribe_audio,
            audio_bytes,
            audio_format,
            speech_settings,
            speech_settings.language,
        )
    except speech.SpeechError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"text": text}


@app.post("/api/speech/synthesize")
async def synthesize_speech(request: SynthesisRequest):
    """Synthesize spoken audio for one passage of text."""
    text = request.text.strip()
    if not text:
        raise HTTPException(
            status_code=400, detail="Nothing to synthesize: the text is empty."
        )
    try:
        audio = await asyncio.to_thread(speech.synthesize_speech, text, speech_settings)
    except speech.SpeechError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(content=audio.content, media_type=audio.media_type)


async def _pump_events(subscriber: queue.Queue, websocket: WebSocket):
    """Forward one connection's queued session events to its WebSocket."""
    while True:
        try:
            event = await asyncio.to_thread(subscriber.get, True, 1.0)
        except queue.Empty:
            continue
        try:
            await websocket.send_json(event)
        except Exception:
            # A closed or stalled socket ends the pump; say so, since a
            # silently dead pump leaves the queue growing behind it.
            logger.info("Event pump stopped for a closed WebSocket.", exc_info=True)
            return


def _kill_background(record: SessionRecord, message_type: str, background_id: str):
    """Run a modal's stop request off the event loop.

    A kill talks to the pod (signals, artifact copies), which can take
    seconds; blocking the WebSocket receive loop would stall every
    other client message. Failures surface as error events.
    """

    def run():
        try:
            if record.container is None and not is_unleashed():
                raise RuntimeError("the pod is not running")
            if message_type == "process_kill":
                processes.kill_process(
                    background_id,
                    container=record.container,
                    registry=record.background_registry(),
                    by="user",
                )
            else:
                subagents.kill_subagent(
                    background_id,
                    container=record.container,
                    registry=record.background_registry(),
                    by="user",
                )
        except Exception as exc:
            logger.exception("Modal kill failed for '%s'", background_id)
            record.push(
                {
                    "type": "error",
                    "text": f"Could not stop '{background_id}': {exc}",
                }
            )

    threading.Thread(target=run, name="syna-modal-kill", daemon=True).start()


@app.websocket("/ws/{client_id}")
async def websocket_endpoint(websocket: WebSocket, client_id: str):
    """Two-way realtime channel between one client and its session.

    With a token in force, origin and token checks run before accept:
    browsers do not same-origin restrict WebSockets, so the server
    enforces it; a missing Origin comes from the file:// fallback
    client and still needs the token, and closing before accepting
    denies the handshake with an HTTP 403. The subscriber registers
    under the same lock push() holds, so any event pushed from that
    point lands in this connection's queue, and the history snapshot
    carries everything before it, exactly once, no gap."""
    if AUTH_TOKEN:
        origin = websocket.headers.get("origin", "")
        if origin and not _is_local_origin(origin):
            await websocket.close(code=1008)
            return
        if not _remote_owner_allowed(
            websocket.headers.get("host", ""),
            websocket.headers.get("tailscale-user-login", ""),
        ):
            await websocket.close(code=1008)
            return
        if websocket.query_params.get(AUTH_QUERY, "") != AUTH_TOKEN:
            await websocket.close(code=1008)
            return
    await websocket.accept()
    client_id = _sanitize_client_id(client_id)
    tab_id = str(websocket.query_params.get("tab") or "")
    connection_id = uuid.uuid4().hex
    subscriber: queue.Queue = queue.Queue()
    lease = _attach_tab_connection(client_id, tab_id, connection_id, subscriber)
    if lease is not None:
        await websocket.send_json({"type": "tab_locked"})
        await websocket.close()
        return
    try:
        record = get_or_create_session(client_id)
    except Exception as exc:
        _detach_tab_connection(client_id, tab_id, connection_id)
        logger.exception("Session creation failed for client %s", client_id)
        await websocket.send_json(
            {"type": "error", "text": f"Could not start a session: {exc}"}
        )
        await websocket.close()
        return
    record.touch()

    with record.event_log_lock:
        history = list(record.event_log)
        record.subscribers.append(subscriber)
        record.connected = True
    try:
        for event in history:
            await websocket.send_json(event)
        await websocket.send_json({"type": "history_done"})
        # The replayed backlog ends on the last persisted event, which is
        # often a "Thinking..." status notice: busy/ready are pushed
        # non-persistent by design, so nothing in the log would ever
        # clear the pill after a reload. One authoritative live event
        # settles the client on the worker's actual turn state.
        if record.container_starting:
            await websocket.send_json(
                {"type": "preparing", "text": CONTAINER_STARTING_TEXT}
            )
        else:
            await websocket.send_json(
                {"type": "busy" if record.busy.is_set() else "ready"}
            )
    except Exception:
        with record.event_log_lock:
            if subscriber in record.subscribers:
                record.subscribers.remove(subscriber)
            record.connected = bool(record.subscribers)
        return

    pump_task = asyncio.create_task(_pump_events(subscriber, websocket))

    try:
        while True:
            data = await websocket.receive_json()
            if not _tab_is_current(client_id, tab_id):
                await websocket.send_json({"type": "tab_locked"})
                break
            record.touch()
            message_type = data.get("type")
            if message_type == "message":
                if record.fenced.is_set():
                    continue
                item = _inbox_item_from_message(data)
                if item is None:
                    continue
                content = item["content"]
                if record.pending_question.active:
                    resolved, was_permission = record.answer_pending_question(
                        content, include_kind=True
                    )
                else:
                    resolved, was_permission = False, False
                if resolved:
                    if not was_permission:
                        record.push({"type": "user_message", "content": content})
                    continue
                if record.store is not None and record.store.message_already_seen(
                    record.chat_id, item["id"]
                ):
                    continue
                _maybe_auto_title(record, content)
                was_queued = record.busy.is_set()
                item["was_queued"] = was_queued
                record.push(
                    {
                        "type": "user_message",
                        "content": content,
                        "id": item.get("id"),
                        "queued": was_queued,
                    }
                )
                record.enqueue_message(item)
            elif message_type == "requeue":
                item_id = str(data.get("id", ""))
                if item_id:
                    record.requeue_frozen(item_id)
            elif message_type == "send_now":
                item_id = str(data.get("id", ""))
                if item_id:
                    record.send_queued_now(item_id)
            elif message_type == "revert_queued":
                item_id = str(data.get("id", ""))
                if item_id:
                    record.revert_queued_message(item_id)
            elif message_type == "cancel_queued":
                item_id = str(data.get("id", ""))
                if item_id:
                    record.cancel_queued_message(item_id)
            elif message_type == "command":
                _handle_web_command(record, data)
            elif message_type == "answer":
                choice = str(data.get("choice", "")).strip()
                if not choice:
                    continue
                resolved, was_permission = record.answer_pending_question(
                    choice, include_kind=True
                )
                if resolved and not was_permission:
                    record.push({"type": "user_message", "content": choice})
            elif message_type == "stop":
                record.session.cancel()
                record.release_pending_question()
            elif message_type == "rewind":
                key = str(data.get("id", "")).strip()
                if not key:
                    continue
                mode = "all" if data.get("mode") == "all" else "messages"
                _route_rewind(record, key, mode)
            elif message_type in ("process_kill", "subagent_kill"):
                background_id = str(data.get("id", "")).strip()
                if background_id:
                    _kill_background(record, message_type, background_id)
    except WebSocketDisconnect:
        pass
    finally:
        pump_task.cancel()
        with record.event_log_lock:
            if subscriber in record.subscribers:
                record.subscribers.remove(subscriber)
            record.connected = bool(record.subscribers)
        _detach_tab_connection(client_id, tab_id, connection_id)
        record.touch()


_shutdown_console_logger = logging.getLogger("uvicorn.error")


class _ShutdownAwareServer(uvicorn.Server):
    """Uvicorn server that logs the shutdown signal before the graceful stop.

    Uvicorn prints "Shutting down" only once the signal has been
    received, so a syna-level line (sent to both the syna log file and
    uvicorn's console logger) separates "the signal arrived and
    shutdown is running" from "the terminal never delivered it"; on
    Windows, Ctrl+C copies instead of interrupting whenever text is
    selected in the window, which otherwise looks exactly like a dead
    server. The second SIGINT is uvicorn's force quit: it cancels
    running tasks and skips the lifespan cleanup, so it is announced
    differently.
    """

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if self.should_exit:
            message = "Second shutdown signal received, forcing exit..."
        else:
            message = f"Shutdown signal received (signal {sig}), stopping server..."
        logger.info(message)
        _shutdown_console_logger.info(message)
        super().handle_exit(sig, frame)


def build_server_config(host: str, port: int) -> uvicorn.Config:
    """Build the server's uvicorn config with a bounded graceful shutdown.

    The grace limit (`shutdown_graceful_timeout_s`, default
    DEFAULT_SHUTDOWN_GRACE_SECONDS) stops shutdown from waiting forever
    on a lingering connection (an open WebSocket the browser refuses
    to close), which made Ctrl+C look ineffective on long-running
    servers.
    """
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=int(
            config.get("shutdown_graceful_timeout_s", DEFAULT_SHUTDOWN_GRACE_SECONDS)
        ),
    )


def run_server(host: str, port: int) -> None:
    """Run the FastAPI app on the shutdown-aware uvicorn server.

    On Windows a native console control handler is installed before
    uvicorn starts. It clears any inherited ignore-Ctrl+C attribute and
    invokes the server's own `handle_exit` directly on the console control
    thread, so Ctrl+C and Ctrl+Break are observed even when the Python
    signal path is missed. The handler is removed when the server exits.
    """
    server = _ShutdownAwareServer(build_server_config(host, port))
    bridge = WindowsConsoleControlBridge(lambda sig: server.handle_exit(sig, None))
    installed = bridge.install()
    if sys.platform == "win32":
        if installed:
            logger.info("Windows console control handler installed for Ctrl+C.")
        else:
            logger.warning(
                "Windows console control handler could not be installed;"
                " Ctrl+C relies on Python signal delivery."
            )
    try:
        server.run()
    finally:
        bridge.uninstall()


def _prepare_pod_image():
    """Warm the cached pod image in the background at server startup."""
    try:
        image = prepare_pod_image()
    except Exception:
        logger.exception("Pod image preparation failed; using the base image.")
        return
    if image:
        logger.info("Pod image is ready for subsequent sessions: %s", image)


def main():
    """Start the Syna web server."""
    parser = argparse.ArgumentParser(prog="syna")
    parser.add_argument(
        "--unleashed",
        action="store_true",
        help="run tools directly on the host without container isolation",
    )
    arguments = parser.parse_args()
    configure_runtime(arguments.unleashed)
    if arguments.unleashed:
        warning = (
            "Unleashed mode is active. Tools run directly on the host without"
            " container isolation."
        )
        logger.warning(warning)
        print(f"WARNING: {warning}")

    if selfupdate.check("syna-agent", enabled=load_auto_update_enabled()):
        return
    if not arguments.unleashed:
        try:
            cleanup_managed_containers()
        except Exception:
            logger.exception("Could not clean up stale Syna pods")
        threading.Thread(
            target=_prepare_pod_image,
            name="syna-pod-image",
            daemon=True,
        ).start()
    global AUTH_TOKEN
    AUTH_TOKEN = secrets.token_urlsafe(32)
    port = _server_port()
    host = str(config.get("server_host", "127.0.0.1"))
    if REMOTE_ACCESS is not None and not _loopback_binding():
        raise RuntimeError(
            "Tailscale remote access requires server_host to be a loopback"
            " address such as 127.0.0.1."
        )
    if REMOTE_ACCESS is not None and arguments.unleashed:
        warning = (
            "Remote access is enabled while --unleashed is active. Remote"
            " clients get direct access to the host."
        )
        logger.warning(warning)
        print(f"WARNING: {warning}")
    url = f"http://127.0.0.1:{port}/"

    if setup.setup_incomplete():
        import webbrowser

        def open_browser():
            time.sleep(1.5)
            webbrowser.open(url)

        threading.Thread(target=open_browser, daemon=True).start()

    remote_gateway = None
    try:
        remote_gateway = start_remote_gateway(get_env(), port)
        run_server(host=host, port=port)
    except KeyboardInterrupt:
        pass
    finally:
        if remote_gateway is not None:
            remote_gateway.stop()
        try:
            logger.info("Shutting down Syna server, cleaning up...")
            shutdown_all_sessions()
        except Exception:
            logger.exception("Error during server shutdown")
