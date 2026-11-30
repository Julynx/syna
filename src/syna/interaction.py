"""User-interaction bridge between ask_user and permission prompts.

Tools never touch sessions, servers, or terminals directly. Before running
a turn, a host interface (web server, CLI) registers a responder for the
thread that will execute the turn; parse.py propagates it into the tool
worker thread the same way it propagates the container binding. The
ask_user tool calls ask() and blocks until the responder returns the
user's answer, or until the task is stopped (InteractionCancelled). The
same bridge carries per-call tool-permission approvals: parse.py asks
"Allow this call?" through it, and PendingQuestion records whether a
question was a permission approval so interfaces can keep its answer
out of the chat transcript.
"""

import queue
import threading


class InteractionError(Exception):
    """Raised when no responder is attached to carry a question."""


class InteractionCancelled(Exception):
    """Raised when the user stopped the task before answering a question."""


_local = threading.local()


def register_responder(responder) -> None:
    """Bind the question responder to the calling thread."""
    _local.responder = responder


def unregister_responder() -> None:
    """Unbind the calling thread's responder."""
    _local.responder = None


def get_responder():
    """Return the responder bound to the calling thread, if any."""
    return getattr(_local, "responder", None)


def ask(question_text: str, choices: list[str]) -> str:
    """Ask the user a question and block until an answer arrives.

    Raises InteractionError when the calling context has no responder
    (non-interactive runs), and InteractionCancelled when the task was
    stopped while the question was pending.
    """
    responder = get_responder()
    if responder is None:
        raise InteractionError("No interactive user is attached to this session.")
    return responder(question_text, choices)


class PendingQuestion:
    """State of one ask_user or permission question awaiting the answer.

    The session's worker thread opens the question and blocks on the
    returned answer queue; the interface's own threads (WebSocket
    handler, signal handlers) resolve or release it from outside.
    The permission flag travels with the question and is read back
    atomically with the resolution via `take_permission()`, so an
    answer racing the worker's release can never be mistaken for a
    chat message.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._answers: queue.Queue | None = None
        self._permission = False
        self._resolved_permission = False

    def open(self, permission: bool = False) -> queue.Queue:
        """Register a pending question and return its answer queue.

        `permission` marks a per-call tool-permission approval rather
        than an ask_user question.
        """
        with self._lock:
            self._answers = queue.Queue()
            self._permission = permission
            return self._answers

    def resolve(self, answer: str | None) -> bool:
        """Deliver an answer (None marks a cancellation).

        Returns False when no question is pending, so a stale answer
        arriving after a release is ignored instead of queued. When a
        question is resolved, its permission flag is stored for
        `take_permission()` under the same lock, so a caller reads it
        atomically with the resolution.
        """
        with self._lock:
            answers = self._answers
            if answers is None:
                return False
            self._answers = None
            self._resolved_permission = self._permission
            self._permission = False
        answers.put(answer)
        return True

    def take_permission(self) -> bool:
        """Return and clear the resolved question's permission flag."""
        with self._lock:
            permission = self._resolved_permission
            self._resolved_permission = False
            return permission

    @property
    def active(self) -> bool:
        """Whether a question is currently waiting for an answer."""
        with self._lock:
            return self._answers is not None
