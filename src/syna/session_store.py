"""SQLite storage for persistent web chats.

A client owns any number of chats, but has one selected active chat.
Every chat keeps an ordered display-event log, a canonical model
transcript, and identifiers for its per-chat Docker volumes.  The
store is the authority for all of that data; the in-memory session
records are only the currently running runtime.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .config import get_data_home, get_logger

DEFAULT_CHAT_TITLE = "New session"
AUTO_TITLE_LIMIT = 64
SCHEMA_VERSION = 1


def _now() -> float:
    """Return the current Unix timestamp."""
    return time.time()


def chat_store_path() -> Path:
    """Return the configured SQLite path for persistent web chats."""
    override = os.environ.get("SYNA_SESSION_DB")
    if override:
        return Path(override)
    return get_data_home() / "sessions.sqlite3"


def workspace_volume_name(chat_id: str) -> str:
    """Return the Docker volume name holding a chat's workspace."""
    return f"syna-chat-{chat_id}-workspace"


def state_volume_name(chat_id: str) -> str:
    """Return the Docker volume name holding container-side state."""
    return f"syna-chat-{chat_id}-state"


def uploads_volume_name(chat_id: str) -> str:
    """Return the Docker volume name holding a chat's uploads."""
    return f"syna-chat-{chat_id}-uploads"


def make_auto_title(content: str, limit: int = AUTO_TITLE_LIMIT) -> str:
    """Derive a stable short session name from its first user message."""
    first_line = next(
        (line.strip() for line in str(content).splitlines() if line.strip()),
        "",
    )
    normalized = " ".join(first_line.split())
    if not normalized:
        return DEFAULT_CHAT_TITLE
    if len(normalized) <= limit:
        return normalized
    clipped = normalized[: limit - 1].rstrip()
    if " " in clipped:
        clipped = clipped.rsplit(" ", 1)[0]
    return clipped.rstrip(" .,:;") + "..."


class SessionStore:
    """Thread-safe SQLite-backed store for clients, chats, and events."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else chat_store_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path),
            check_same_thread=False,
            timeout=30.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._init_schema()

    def close(self) -> None:
        """Close the SQLite connection."""
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        """Create the schema and apply the simple version migration."""
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(f"Chat store schema {version} is newer than supported")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS clients (
                client_id TEXT PRIMARY KEY,
                active_chat_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chats (
                chat_id TEXT PRIMARY KEY,
                client_id TEXT NOT NULL REFERENCES clients(client_id)
                    ON DELETE CASCADE,
                title TEXT NOT NULL,
                auto_title INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                workspace_volume TEXT NOT NULL,
                state_volume TEXT NOT NULL,
                uploads_volume TEXT NOT NULL,
                environment_epoch INTEGER NOT NULL DEFAULT 0,
                in_turn INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_chats_client
                ON chats(client_id, updated_at DESC);

            CREATE TABLE IF NOT EXISTS chat_events (
                chat_id TEXT NOT NULL REFERENCES chats(chat_id)
                    ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                event_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (chat_id, seq)
            );

            CREATE TABLE IF NOT EXISTS chat_transcripts (
                chat_id TEXT PRIMARY KEY REFERENCES chats(chat_id)
                    ON DELETE CASCADE,
                state_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS client_commands (
                client_id TEXT NOT NULL,
                command_id TEXT NOT NULL,
                response_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (client_id, command_id)
            );

            CREATE TABLE IF NOT EXISTS frozen_messages (
                id TEXT PRIMARY KEY,
                chat_id TEXT NOT NULL REFERENCES chats(chat_id)
                    ON DELETE CASCADE,
                content TEXT NOT NULL,
                allegro INTEGER NOT NULL DEFAULT 0,
                position INTEGER NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_frozen_chat
                ON frozen_messages(chat_id, position);
            """
        )
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(chats)").fetchall()
        }
        if "in_turn" not in columns:
            self._conn.execute(
                "ALTER TABLE chats ADD COLUMN in_turn INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn.commit()

    def _row_to_chat(self, row: sqlite3.Row, active_chat_id: str | None = None):
        chat = dict(row)
        if active_chat_id is not None:
            chat["active"] = chat["chat_id"] == active_chat_id
        return chat

    def ensure_client(self, client_id: str) -> dict[str, Any]:
        """Ensure a client exists and return its record."""
        now = _now()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM clients WHERE client_id = ?", (client_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO clients (client_id, active_chat_id, created_at,"
                    " updated_at) VALUES (?, NULL, ?, ?)",
                    (client_id, now, now),
                )
                row = self._conn.execute(
                    "SELECT * FROM clients WHERE client_id = ?", (client_id,)
                ).fetchone()
        return dict(row)

    def list_chats(self, client_id: str) -> list[dict[str, Any]]:
        """Return all chats for a client, newest activity first."""
        with self._lock:
            client = self._conn.execute(
                "SELECT active_chat_id FROM clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
            active_id = client["active_chat_id"] if client else None
            rows = self._conn.execute(
                "SELECT * FROM chats WHERE client_id = ?"
                " ORDER BY updated_at DESC, created_at DESC",
                (client_id,),
            ).fetchall()
        return [self._row_to_chat(row, active_id) for row in rows]

    def get_chat(self, client_id: str, chat_id: str) -> dict[str, Any] | None:
        """Return one chat owned by a client, or None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chats WHERE client_id = ? AND chat_id = ?",
                (client_id, chat_id),
            ).fetchone()
        return dict(row) if row else None

    def get_active_chat(self, client_id: str) -> dict[str, Any] | None:
        """Return a client's selected chat, if it exists."""
        client = self.ensure_client(client_id)
        active_id = client.get("active_chat_id")
        if not active_id:
            return None
        return self.get_chat(client_id, active_id)

    def create_chat(
        self,
        client_id: str,
        title: str = DEFAULT_CHAT_TITLE,
        *,
        select: bool = True,
    ) -> dict[str, Any]:
        """Create a chat with generated IDs and per-chat volume names."""
        self.ensure_client(client_id)
        chat_id = uuid.uuid4().hex
        now = _now()
        clean_title = " ".join(str(title or "").split()) or DEFAULT_CHAT_TITLE
        auto_title = 1 if clean_title == DEFAULT_CHAT_TITLE else 0
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO chats (chat_id, client_id, title, auto_title,"
                " created_at, updated_at, workspace_volume, state_volume,"
                " uploads_volume, environment_epoch)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    chat_id,
                    client_id,
                    clean_title,
                    auto_title,
                    now,
                    now,
                    workspace_volume_name(chat_id),
                    state_volume_name(chat_id),
                    uploads_volume_name(chat_id),
                ),
            )
            if select:
                self._conn.execute(
                    "UPDATE clients SET active_chat_id = ?, updated_at = ?"
                    " WHERE client_id = ?",
                    (chat_id, now, client_id),
                )
        return self.get_chat(client_id, chat_id)  # type: ignore[return-value]

    def set_active_chat(self, client_id: str, chat_id: str) -> bool:
        """Select an owned chat as active; return False if it is not owned."""
        if self.get_chat(client_id, chat_id) is None:
            return False
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE clients SET active_chat_id = ?, updated_at = ?"
                " WHERE client_id = ?",
                (chat_id, now, client_id),
            )
            self._conn.execute(
                "UPDATE chats SET updated_at = ? WHERE chat_id = ?",
                (now, chat_id),
            )
        return True

    def clear_active_chat(self, client_id: str) -> None:
        """Clear a client's active chat selection."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE clients SET active_chat_id = NULL, updated_at = ?"
                " WHERE client_id = ?",
                (_now(), client_id),
            )

    def rename_chat(self, client_id: str, chat_id: str, title: str) -> bool:
        """Set a manual title; later automatic naming must not overwrite it."""
        clean = " ".join(str(title or "").split())[:120].strip()
        if not clean:
            return False
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE chats SET title = ?, auto_title = 0, updated_at = ?"
                " WHERE client_id = ? AND chat_id = ?",
                (clean, _now(), client_id, chat_id),
            )
        return cursor.rowcount > 0

    def auto_title(self, chat_id: str, content: str) -> str | None:
        """Apply the first-message title only if the user has not renamed it."""
        title = make_auto_title(content)
        now = _now()
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE chats SET title = ?, auto_title = 0, updated_at = ?"
                " WHERE chat_id = ? AND auto_title = 1",
                (title, now, chat_id),
            )
        if cursor.rowcount == 0:
            return None
        return title

    def delete_chat(self, client_id: str, chat_id: str) -> dict[str, Any] | None:
        """Delete a chat and return its record, including volume handles."""
        chat = self.get_chat(client_id, chat_id)
        if chat is None:
            return None
        with self._lock, self._conn:
            client = self._conn.execute(
                "SELECT active_chat_id FROM clients WHERE client_id = ?",
                (client_id,),
            ).fetchone()
            deleting_active = bool(client and client["active_chat_id"] == chat_id)
            self._conn.execute(
                "DELETE FROM chats WHERE client_id = ? AND chat_id = ?",
                (client_id, chat_id),
            )
            if deleting_active:
                self._conn.execute(
                    "UPDATE clients SET active_chat_id = ("
                    " SELECT chat_id FROM chats WHERE client_id = ?"
                    " ORDER BY updated_at DESC LIMIT 1"
                    "), updated_at = ? WHERE client_id = ?",
                    (client_id, _now(), client_id),
                )
        return chat

    def append_event(self, chat_id: str, event: dict[str, Any]) -> int:
        """Append one display event and return its chat-local sequence."""
        now = _now()
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        with self._lock, self._conn:
            if event.get("type") == "usage":
                self._conn.execute(
                    "DELETE FROM chat_events WHERE chat_id = ?"
                    " AND json_extract(event_json, '$.type') = 'usage'",
                    (chat_id,),
                )
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq"
                " FROM chat_events WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            seq = int(row["next_seq"])
            self._conn.execute(
                "INSERT INTO chat_events (chat_id, seq, event_json, created_at)"
                " VALUES (?, ?, ?, ?)",
                (chat_id, seq, payload, now),
            )
            self._conn.execute(
                "UPDATE chats SET updated_at = ? WHERE chat_id = ?",
                (now, chat_id),
            )
        return seq

    def load_events(self, chat_id: str) -> list[dict[str, Any]]:
        """Return a chat's persisted display history in order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, event_json FROM chat_events"
                " WHERE chat_id = ? ORDER BY seq",
                (chat_id,),
            ).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            try:
                event = json.loads(row["event_json"])
            except json.JSONDecodeError:
                get_logger().warning(
                    "Skipping corrupt chat event %s:%s", chat_id, row["seq"]
                )
                continue
            event["event_seq"] = int(row["seq"])
            events.append(event)
        return events

    def rewind_events(self, chat_id: str, message_id: str) -> int | None:
        """Cut display history at the last event for a user message."""
        with self._lock:
            row = self._conn.execute(
                "SELECT seq FROM chat_events WHERE chat_id = ?"
                " AND json_extract(event_json, '$.type') = 'user_message'"
                " AND json_extract(event_json, '$.id') = ?"
                " ORDER BY seq DESC LIMIT 1",
                (chat_id, message_id),
            ).fetchone()
            if row is None:
                return None
            cut = int(row["seq"])
            with self._conn:
                self._conn.execute(
                    "DELETE FROM chat_events WHERE chat_id = ? AND seq >= ?",
                    (chat_id, cut),
                )
        return cut

    def load_transcript(self, chat_id: str) -> dict[str, Any] | None:
        """Return the stored model transcript state for a chat."""
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM chat_transcripts WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["state_json"])
        except json.JSONDecodeError:
            get_logger().warning("Could not decode transcript for %s", chat_id)
            return None

    def save_transcript(self, chat_id: str, state: dict[str, Any]) -> None:
        """Persist the canonical model transcript and rewind metadata."""
        payload = json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO chat_transcripts (chat_id, state_json, updated_at)"
                " VALUES (?, ?, ?) ON CONFLICT(chat_id) DO UPDATE SET"
                " state_json = excluded.state_json,"
                " updated_at = excluded.updated_at",
                (chat_id, payload, now),
            )

    def record_command(
        self, client_id: str, command_id: str, response: dict[str, Any]
    ) -> None:
        """Remember an idempotent client command result."""
        if not command_id:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO client_commands"
                " (client_id, command_id, response_json, created_at)"
                " VALUES (?, ?, ?, ?)",
                (
                    client_id,
                    command_id,
                    json.dumps(response, ensure_ascii=False),
                    _now(),
                ),
            )

    def command_result(self, client_id: str, command_id: str) -> dict[str, Any] | None:
        """Return a previously recorded command result, if any."""
        if not command_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT response_json FROM client_commands"
                " WHERE client_id = ? AND command_id = ?",
                (client_id, command_id),
            ).fetchone()
        return json.loads(row["response_json"]) if row else None

    def add_frozen_message(
        self,
        chat_id: str,
        message_id: str,
        content: str,
        *,
        allegro: bool = False,
    ) -> None:
        """Persist one suspended follow-up message for a chat."""
        with self._lock, self._conn:
            exists = self._conn.execute(
                "SELECT 1 FROM frozen_messages WHERE id = ?", (message_id,)
            ).fetchone()
            if exists:
                return
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), 0) + 1 AS pos"
                " FROM frozen_messages WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
            self._conn.execute(
                "INSERT INTO frozen_messages"
                " (id, chat_id, content, allegro, position, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    message_id,
                    chat_id,
                    content,
                    1 if allegro else 0,
                    int(row["pos"]),
                    _now(),
                ),
            )

    def list_frozen(self, chat_id: str) -> list[dict[str, Any]]:
        """Return frozen messages for a chat in original order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM frozen_messages WHERE chat_id = ?"
                " ORDER BY position, created_at",
                (chat_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def pop_frozen(self, chat_id: str, message_id: str) -> dict[str, Any] | None:
        """Remove and return one frozen message."""
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM frozen_messages WHERE id = ? AND chat_id = ?",
                (message_id, chat_id),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "DELETE FROM frozen_messages WHERE id = ? AND chat_id = ?",
                (message_id, chat_id),
            )
        return dict(row)

    def begin_turn(self, chat_id: str) -> None:
        """Mark that a turn is executing so an unclean exit can flag it."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chats SET in_turn = 1 WHERE chat_id = ?", (chat_id,)
            )

    def end_turn(self, chat_id: str) -> None:
        """Mark that no turn is executing for a chat."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chats SET in_turn = 0 WHERE chat_id = ?", (chat_id,)
            )

    def recover_interrupted_turns(self) -> list[str]:
        """Mark turns left running by a dead process and record the event."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT chat_id FROM chats WHERE in_turn = 1"
            ).fetchall()
            chat_ids = [str(row["chat_id"]) for row in rows]
            if chat_ids:
                self._conn.execute("UPDATE chats SET in_turn = 0 WHERE in_turn = 1")
        for chat_id in chat_ids:
            self.append_event(
                chat_id,
                {
                    "type": "error",
                    "text": (
                        "The previous turn was interrupted when the Syna server"
                        " restarted. Its work was not resumed automatically."
                    ),
                },
            )
        return chat_ids

    def increment_environment_epoch(self, chat_id: str) -> int:
        """Advance and return the chat's pod-generation counter."""
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE chats SET environment_epoch = environment_epoch + 1"
                " WHERE chat_id = ?",
                (chat_id,),
            )
            row = self._conn.execute(
                "SELECT environment_epoch FROM chats WHERE chat_id = ?",
                (chat_id,),
            ).fetchone()
        return int(row["environment_epoch"]) if row else 0

    def message_already_seen(self, chat_id: str, message_id: str) -> bool:
        """Whether a user message ID is already in a chat's history."""
        if not message_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM chat_events WHERE chat_id = ?"
                " AND json_extract(event_json, '$.type') = 'user_message'"
                " AND json_extract(event_json, '$.id') = ? LIMIT 1",
                (chat_id, message_id),
            ).fetchone()
        return row is not None

    def frozen_message_already_seen(self, chat_id: str, message_id: str) -> bool:
        """Whether an ID is already stored as a frozen message."""
        if not message_id:
            return False
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM frozen_messages WHERE chat_id = ? AND id = ?",
                (chat_id, message_id),
            ).fetchone()
        return row is not None
