"""Runtime execution mode and host-workspace helpers."""

import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from .config import get_logger


@dataclass(frozen=True)
class RuntimeMode:
    """Immutable process-wide execution settings."""

    unleashed: bool
    workspace: Path


_lock = threading.Lock()
_mode = RuntimeMode(False, Path.cwd().resolve())


def configure_runtime(unleashed: bool, workspace: Path | str | None = None) -> None:
    """Set the process execution mode and its host workspace."""
    root = Path(workspace or Path.cwd()).resolve()
    global _mode
    with _lock:
        _mode = RuntimeMode(bool(unleashed), root)


def runtime_mode() -> RuntimeMode:
    """Return the process execution settings."""
    return _mode


def is_unleashed() -> bool:
    """Whether tools execute directly on the host."""
    return _mode.unleashed


def workspace_root() -> Path:
    """Return the host workspace captured when the process started."""
    return _mode.workspace


def resolve_workspace_path(path: str | Path) -> Path:
    """Resolve a tool path against the host workspace when it is relative."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = _mode.workspace / candidate
    return candidate.resolve()


def runtime_storage_path(*parts: str) -> Path:
    """Return a Syna-managed path under the host workspace."""
    return _mode.workspace.joinpath(".syna", *parts)


def session_storage_path(runtime_key: object | None, *parts: str) -> Path:
    """Return a runtime path namespaced to one conversation."""
    identity = "standalone" if runtime_key is None else str(runtime_key)
    session_id = sha256(identity.encode("utf-8")).hexdigest()[:20]
    return runtime_storage_path("sessions", session_id, *parts)


def file_repeat_fingerprint(path: Path) -> str | None:
    """Return a content digest for distinguishing repeated file reads."""
    digest = sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def host_shell() -> str | None:
    """Resolve the host shell executable, pwsh preferred on Windows."""
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        global _host_shell_logged
        if shell and not _host_shell_logged:
            _host_shell_logged = True
            get_logger().info("Host shell resolved to %s.", shell)
        return shell
    return "/bin/sh"


_host_shell_logged = False


def host_shell_is_legacy_powershell() -> bool:
    """Whether Windows commands run on PowerShell 5.1, which lacks `&&`."""
    shell = host_shell()
    return bool(shell) and Path(shell).name.lower() == "powershell.exe"


def host_shell_argv(command: str) -> list[str]:
    """Build the platform-native shell invocation for a command string.

    On Windows the wrapper propagates the real outcome: a native
    executable's exit code wins (even a non-zero one), and a failed
    cmdlet that never sets `$LASTEXITCODE` exits 1 instead of the
    false success a plain `$LASTEXITCODE` check would report.
    """
    if os.name == "nt":
        shell = host_shell()
        if shell is None:
            raise FileNotFoundError("PowerShell is required for host commands.")
        return [
            shell,
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            (
                f"& {{ {command};"
                " if (-not $?) {"
                " if ($LASTEXITCODE) { exit $LASTEXITCODE } else { exit 1 } }"
                " elseif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE } }"
            ),
        ]
    return ["/bin/sh", "-c", command]


def run_host_command(
    command: str,
    arguments: list[str] | None = None,
    timeout_s: float | None = None,
) -> subprocess.CompletedProcess:
    """Run a command in the host workspace with native shell semantics."""
    from .state import ToolCancelled, get_cancel_event

    argv = [command, *arguments] if arguments is not None else host_shell_argv(command)
    process = subprocess.Popen(
        argv,
        cwd=_mode.workspace,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **host_process_creation_options(),
    )
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    while True:
        try:
            output, _ = process.communicate(timeout=0.2)
            get_logger().info(
                "Host command exited with %s (%s bytes captured): %.80s",
                process.returncode,
                len(output or b""),
                command,
            )
            return subprocess.CompletedProcess(argv, process.returncode, output)
        except subprocess.TimeoutExpired:
            cancel_event = get_cancel_event()
            if cancel_event is not None and cancel_event.is_set():
                terminate_process_tree(process)
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    terminate_process_tree(process, force=True)
                    process.communicate()
                raise ToolCancelled()
            if deadline is not None and time.monotonic() >= deadline:
                terminate_process_tree(process)
                try:
                    output, _ = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    terminate_process_tree(process, force=True)
                    output, _ = process.communicate()
                return subprocess.CompletedProcess(argv, 124, output)


def host_output_text(data: bytes) -> str:
    """Decode host command output without losing undecodable bytes."""
    encoding = "mbcs" if os.name == "nt" else "utf-8"
    return data.decode(encoding, errors="replace")


def terminate_process_tree(process: subprocess.Popen, force: bool = False) -> None:
    """Stop a host process and its descendants using platform facilities."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        command = ["taskkill", "/PID", str(process.pid), "/T"]
        if force:
            command.append("/F")
        subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if process.poll() is None and force:
            process.kill()
        return
    import signal

    try:
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
    except ProcessLookupError:
        return


def host_process_creation_options() -> dict:
    """Return Popen options that isolate a process group for cancellation."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}
