"""Host execution and prompt tests for unleashed mode."""

import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.capabilities import processes, rewind, tools
from syna.capabilities.subagents import SubagentRecord, subagent_completion_notice
from syna.conversation.session import build_budget_out_notice, build_prompt
from syna.protocol.compaction import load_compaction_prompt
from syna.protocol.tool_schemas import get_tool_definitions
from syna.runtime import (
    configure_runtime,
    host_shell_argv,
    host_shell_is_legacy_powershell,
    session_storage_path,
)
from syna.state import (
    pop_last_exit_code,
    set_call_output_path,
    set_runtime_key,
)


@contextmanager
def unleashed_mode(workspace=None):
    """Enable unleashed execution and always restore the default mode.

    Without the finally, an assertion failure between configure_runtime
    calls leaves the process-global unleashed flag set for later tests
    in the same run.
    """
    configure_runtime(True, workspace)
    try:
        yield
    finally:
        configure_runtime(False)


POD_PATH_PATTERN = re.compile(
    r"(?<!\.syna)/(?:workspace|tool_outputs|user_messages|home/user)\b"
)


def test_host_command_and_file_tools_use_the_launch_directory():
    """Commands, output persistence, reads, and edits stay host-side."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-files-") as root,
        unleashed_mode(root),
    ):
        workspace = Path(root)
        source = workspace / "notes.txt"
        source.write_text("first line\nsecond line\n", encoding="utf-8")
        output_path = workspace / ".syna" / "tool_outputs" / "command.txt"
        set_call_output_path(str(output_path))
        try:
            result = tools.execute_command(
                sys.executable,
                ["-c", "print('host-command')"],
            )
        finally:
            set_call_output_path(None)
        assert "host-command" in result
        assert "host-command" in output_path.read_text(encoding="utf-8")
        assert "first line" in tools.read_file("notes.txt")
        diff = tools.edit_file(
            "notes.txt",
            [
                {
                    "name": "replace_string",
                    "args": {
                        "old_string": "second line",
                        "new_string": "updated line",
                    },
                }
            ],
        )
        assert "updated line" in diff
        assert "updated line" in source.read_text(encoding="utf-8")
        assert tools.share_file("notes.txt")["path"] == str(source.resolve())
        assert pop_last_exit_code() == 0


def test_host_command_empty_output_names_the_exit_code():
    """An empty result is explicit about succeeding with no output."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-empty-") as root,
        unleashed_mode(root),
    ):
        set_call_output_path(None)
        result = tools.execute_command(
            sys.executable,
            ["-c", "import sys; sys.exit(0)"],
        )
        assert result == "(exit 0, no output)", result


def test_host_command_chaining_and_exit_codes():
    """Chained commands run and failures keep honest exit codes."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-chain-") as root,
        unleashed_mode(root),
    ):
        output_dir = Path(root) / ".syna" / "tool_outputs"

        def run(command: str) -> str:
            set_call_output_path(str(output_dir / f"{abs(hash(command)) % 10000}.txt"))
            try:
                return tools.execute_command(command)
            finally:
                set_call_output_path(None)

        try:
            if os.name == "nt":
                chain = (
                    "echo a && echo b"
                    if not host_shell_is_legacy_powershell()
                    else "echo a; echo b"
                )
                failing_cmdlet = "Set-Location Z:\\definitely-not-a-real-path"
                failing_native = f"& '{sys.executable}' -c \"import sys; sys.exit(3)\""
            else:
                chain = "echo a && echo b"
                failing_cmdlet = None
                failing_native = (
                    f"{shlex.quote(sys.executable)} -c 'import sys; sys.exit(3)'"
                )
            result = run(chain)
            assert pop_last_exit_code() == 0
            assert "a" in result
            assert "b" in result
            if failing_cmdlet is not None:
                run(failing_cmdlet)
                assert pop_last_exit_code() == 1
            run(failing_native)
            assert pop_last_exit_code() == 3
        finally:
            set_call_output_path(None)


def test_host_process_runs_and_keeps_output():
    """Background processes use the host shell and host artifact files."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-process-") as root,
        unleashed_mode(root),
    ):
        runtime_key = object()
        set_runtime_key(runtime_key)
        try:
            registry = processes.registry_for(None, runtime_key)
            command = (
                "Write-Output host-process"
                if os.name == "nt"
                else "printf host-process"
            )
            spawned = processes.spawn_process(
                command,
                registry=registry,
                runtime_cap_s=10,
            )
            assert "error" not in spawned, spawned
            process = registry.processes[spawned["name"]]
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                state, stdout, _stderr, _finished = processes.check_process_state(
                    None, process.dir
                )
                if state != "running":
                    break
                time.sleep(0.05)
            assert state == "exited:0", (state, stdout)
            assert "host-process" in stdout
            assert Path(process.dir, "stdout").is_file()
        finally:
            processes.drop_registry(None, runtime_key)
            set_runtime_key(None)


def test_host_watcher_cap_kills_the_process(monkeypatch):
    """The unleashed watcher enforces the runtime cap and reports 124."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-cap-") as root,
        unleashed_mode(root),
    ):
        monkeypatch.setattr(processes, "WATCHER_POLL_INTERVAL_S", 0.5)
        monkeypatch.setattr(processes, "TIMEOUT_KILL_GRACE_S", 1)
        runtime_key = object()
        set_runtime_key(runtime_key)
        completions = []
        try:
            registry = processes.registry_for(None, runtime_key)
            registry.completion_sink = completions.append
            command = "Start-Sleep -Seconds 30" if os.name == "nt" else "sleep 30"
            spawned = processes.spawn_process(
                command,
                registry=registry,
                runtime_cap_s=1,
            )
            assert "error" not in spawned, spawned
            process = registry.processes[spawned["name"]]
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                with registry.lock:
                    state = process.state
                if state == "exited":
                    break
                time.sleep(0.1)
            assert state == "exited", state
            assert process.exit_code == processes.CAP_EXIT_CODE
            notice_deadline = time.monotonic() + 5
            while not completions and time.monotonic() < notice_deadline:
                time.sleep(0.05)
            assert completions, "the capped process fired no completion notice"
            assert "runtime cap" in completions[0]["model_notice"]
        finally:
            processes.drop_registry(None, runtime_key)
            set_runtime_key(None)


def test_unleashed_mode_disables_host_rewind():
    """Unleashed rewinds are off: a rollback would touch the launch directory."""
    if not rewind.available_for_host():
        raise AssertionError("rewind must be disabled while running unleashed")
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-rewind-off-") as root,
        unleashed_mode(root),
    ):
        assert not rewind.available_for_host()
        assert rewind.snapshot_host() is None
        assert rewind.rollback_host("0" * 40) is False


def _with_rewind_gate_open(monkeypatch):
    """Open the disabled-unleashed rewind gate to cover the machinery."""
    monkeypatch.setattr(rewind, "available_for_host", lambda: True)


def test_host_workspace_checkpoint_restores_files(monkeypatch):
    """Host checkpoints restore workspace files without touching user Git."""
    _with_rewind_gate_open(monkeypatch)
    if not rewind.available_for_host():
        return
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-rewind-") as root,
        unleashed_mode(root),
    ):
        workspace = Path(root)
        tracked = workspace / "report.txt"
        tracked.write_text("before\n", encoding="utf-8")
        snapshot = rewind.snapshot_host()
        assert snapshot is not None
        tracked.write_text("after\n", encoding="utf-8")
        (workspace / "new.txt").write_text("new\n", encoding="utf-8")
        assert rewind.rollback_host(snapshot["tree"], snapshot["nested"])
        assert tracked.read_text(encoding="utf-8") == "before\n"
        assert not (workspace / "new.txt").exists()


def test_host_workspace_checkpoint_restores_nested_repositories(monkeypatch):
    """Host checkpoints revert nested repo files but keep their Git store."""
    _with_rewind_gate_open(monkeypatch)
    if not rewind.available_for_host():
        return
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-nested-") as root,
        unleashed_mode(root),
    ):
        workspace = Path(root)
        nested = workspace / "lib"
        nested.mkdir()
        tracked = nested / "module.py"
        tracked.write_text("before\n", encoding="utf-8")

        def git(*arguments: str) -> None:
            subprocess.run(
                ["git", *arguments],
                cwd=nested,
                check=True,
                capture_output=True,
            )

        git("init", "-q")
        git(
            "-c",
            "user.name=Syna Test",
            "-c",
            "user.email=syna-test@example.com",
            "add",
            "module.py",
        )
        git(
            "-c",
            "user.name=Syna Test",
            "-c",
            "user.email=syna-test@example.com",
            "commit",
            "-q",
            "-m",
            "before",
        )
        snapshot = rewind.snapshot_host()
        assert snapshot is not None
        tracked.write_text("after\n", encoding="utf-8")
        assert rewind.rollback_host(snapshot["tree"], snapshot["nested"])
        assert tracked.read_text(encoding="utf-8") == "before\n"
        assert (nested / ".git").is_dir()
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=nested,
            check=True,
            capture_output=True,
        ).stdout
        assert head.strip()


def test_host_rewind_store_falls_back_when_the_primary_is_unusable(monkeypatch):
    """A home-directory workspace keeps working checkpoints via .syna."""
    _with_rewind_gate_open(monkeypatch)
    if not rewind.available_for_host():
        return
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-rewind-fb-") as root,
        unleashed_mode(root),
    ):
        blocked = Path(root) / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        unusable = blocked / "store"
        monkeypatch.setattr(
            rewind,
            "_host_store_candidates",
            lambda _root: [unusable, rewind.runtime_storage_path("rewind-store")],
        )
        workspace = Path(root)
        tracked = workspace / "report.txt"
        tracked.write_text("before\n", encoding="utf-8")
        snapshot = rewind.snapshot_host()
        assert snapshot is not None
        store = workspace / ".syna" / "rewind-store"
        assert (store / "HEAD").is_file()
        tracked.write_text("after\n", encoding="utf-8")
        assert rewind.rollback_host(snapshot["tree"], snapshot["nested"])
        assert tracked.read_text(encoding="utf-8") == "before\n"
        assert (store / "HEAD").is_file()


def test_host_prompt_and_schemas_have_no_pod_or_environment_references():
    """Unleashed model-facing prompts and tool descriptions describe the host."""
    with unleashed_mode():
        prompt = build_prompt()
        schemas = get_tool_definitions(unleashed=True)
        serialized_schemas = repr(schemas)
        model_text = "\n".join(
            [
                prompt,
                serialized_schemas,
                load_compaction_prompt(),
                build_budget_out_notice([]),
                processes.process_completion_notice(
                    processes.ProcessRecord(
                        id="process_0001",
                        command="echo host",
                        dir=".syna/processes/process_0001",
                        state="exited",
                        exit_code=0,
                    )
                ),
                subagent_completion_notice(
                    SubagentRecord(
                        id="subagent_0001",
                        goal="inspect files",
                        level=2,
                        state="finished",
                        response="complete",
                    )
                ),
            ]
        )
        assert re.search(r"\bpod\b|\benvironment\b", model_text, re.IGNORECASE) is None
        assert (
            re.search(r"\bpod\b|\benvironment\b", serialized_schemas, re.IGNORECASE)
            is None
        )
        assert POD_PATH_PATTERN.search(prompt) is None
        assert POD_PATH_PATTERN.search(serialized_schemas) is None
        assert "host workspace" in prompt
        assert "host's native shell" in serialized_schemas
        assert "create a notes file under `.syna/` in the launch" in prompt
        assert "notes/progress.md`)" in prompt


def test_host_shell_is_native_to_the_platform():
    """Windows uses PowerShell and POSIX systems use a POSIX shell.

    The legacy-PowerShell warning lives on the model-facing surfaces,
    not in the argv: the unleashed prompt's chaining bullet (here) and
    the execute_command schema transform both tell the shell lacks `&&`.
    """
    shell_argv = host_shell_argv("echo host")
    if os.name == "nt":
        assert Path(shell_argv[0]).name.lower().startswith(("powershell", "pwsh"))
        if host_shell_is_legacy_powershell():
            with unleashed_mode():
                assert "does not support `&&`" in build_prompt()
    else:
        assert shell_argv[:2] == ["/bin/sh", "-c"]


def test_windows_command_output_survives_the_model_view():
    """PowerShell `\r\n` output is not collapsed into an empty result.

    The failure behind this test: every PowerShell line ends in a
    carriage return, and the progress-line collapser treated that as a
    progress update, erasing the whole output to "(no output)" while
    the saved file kept the full text.
    """
    from syna.protocol.output import bounded_output

    raw = (
        "\x1b[31;1mtouch: \x1b[31;1mThe term 'touch' is not recognized"
        " as a name of a cmdlet.\x1b[0m\r\n"
        "\x1b[31;1mCheck the spelling of the name.\x1b[0m\r\n"
    )
    bounded = bounded_output(raw, 40000, "saved-to-path")
    assert "touch: " in bounded
    assert "Check the spelling" in bounded
    assert "(no output)" not in bounded
    assert "\x1b" not in bounded
    assert "\r" not in bounded

    progress = "Downloading 50%\rDownloading 75%\rDone\r\ncomplete\n"
    assert bounded_output(progress, 40000, None) == "Done\ncomplete\n"


def test_host_artifact_paths_are_namespaced_per_session():
    """Concurrent host sessions do not share tool artifact directories."""
    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-paths-") as root,
        unleashed_mode(root),
    ):
        first = session_storage_path("session-one", "uploads")
        second = session_storage_path("session-two", "uploads")
        assert first != second
        assert first.is_relative_to(Path(root))
        assert second.is_relative_to(Path(root))


def test_unleashed_setup_does_not_require_a_container_engine(monkeypatch):
    """Provider configuration remains required, but engine detection is skipped."""
    from syna import setup

    with unleashed_mode():
        monkeypatch.setattr(
            setup,
            "config_status",
            lambda: {"has_model": True, "has_key": True, "needs_key": True},
        )

        def engine_probe_was_called():
            raise AssertionError("unleashed setup must not detect a container engine")

        monkeypatch.setattr(setup, "detect_engine", engine_probe_was_called)
        assert not setup.setup_incomplete()


def test_host_images_can_be_served_from_the_workspace():
    """Unleashed image paths are served from the launch directory only."""
    from syna import server

    with (
        tempfile.TemporaryDirectory(prefix="syna-unleashed-images-") as root,
        unleashed_mode(root),
    ):
        workspace = Path(root)
        image_path = workspace / "generated.png"
        Image.new("RGB", (4, 4), color="blue").save(image_path)
        client_id = "unleashed-image-test"
        serve_cache = workspace / "serve-cache"
        serve_cache.mkdir()
        previous = server._sessions.get(client_id)
        server._sessions[client_id] = SimpleNamespace(
            tmp_dir=serve_cache,
            client_id=client_id,
            image_cache={},
        )
        try:
            response = server.serve_pod_image(
                client_id, path=str(image_path), download=True
            )
            assert Path(response.path).is_file()
            assert response.headers["content-type"] == "image/png"
        finally:
            if previous is None:
                server._sessions.pop(client_id, None)
            else:
                server._sessions[client_id] = previous


def test_unleashed_settings_disable_checkpoints(monkeypatch):
    """Settings report checkpoints off and refuse to enable them."""
    import asyncio

    from syna import server

    with unleashed_mode():
        monkeypatch.setattr(
            server,
            "load_config",
            lambda: {"checkpoints_enabled": True},
        )
        settings = server.get_settings()
        assert settings["config"]["checkpoints_enabled"] is False

        request = server.SettingsUpdateRequest(
            env={}, config={"checkpoints_enabled": True}
        )
        try:
            asyncio.run(server.save_settings(request))
        except server.HTTPException as exc:
            assert exc.status_code == 400
            assert "unleashed" in exc.detail
        else:
            raise AssertionError("Enabling checkpoints in unleashed mode was accepted.")


def main():
    """Run the unleashed-mode test suite."""
    run_suite(
        [
            test_host_command_and_file_tools_use_the_launch_directory,
            test_host_command_empty_output_names_the_exit_code,
            test_host_command_chaining_and_exit_codes,
            test_host_process_runs_and_keeps_output,
            test_host_watcher_cap_kills_the_process,
            test_host_workspace_checkpoint_restores_files,
            test_host_workspace_checkpoint_restores_nested_repositories,
            test_host_rewind_store_falls_back_when_the_primary_is_unusable,
            test_host_prompt_and_schemas_have_no_pod_or_environment_references,
            test_host_shell_is_native_to_the_platform,
            test_windows_command_output_survives_the_model_view,
            test_host_artifact_paths_are_namespaced_per_session,
            test_unleashed_setup_does_not_require_a_container_engine,
            test_unleashed_mode_disables_host_rewind,
            test_unleashed_settings_disable_checkpoints,
            test_host_images_can_be_served_from_the_workspace,
        ]
    )


if __name__ == "__main__":
    main()
