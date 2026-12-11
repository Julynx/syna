"""Smoke tests for the security and reliability hardening changes.

One suite per changed behavior: the masked API key round-trip, the
settings/config key whitelist, the contained upload destination, the
config-path and corrupted-config guards, the setup-check cache, the
tool-signature cache, the browser output truncation, the compaction
word-boundary rewrite, and the CLI exit teardown.
"""

import os
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))

from _runner import run_suite


@contextmanager
def temp_data_home():
    """Run the block with a fresh SYNA_HOME and every cache cleared."""
    home = tempfile.mkdtemp(prefix="syna-smoke-home-")
    from syna import paths
    from syna.config import load_config

    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home
    paths.get_data_home.cache_clear()
    load_config.cache_clear()
    try:
        yield Path(home)
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        load_config.cache_clear()


@contextmanager
def unleashed_mode(workspace=None):
    """Enable unleashed execution and always restore the default mode."""
    from syna.runtime import configure_runtime

    configure_runtime(True, workspace)
    try:
        yield
    finally:
        configure_runtime(False)


# --- masked API key ----------------------------------------------------------


def test_config_status_masks_the_stored_api_key():
    from syna import setup

    with temp_data_home() as home:
        (home / ".env").write_text("OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890\n")
        status = setup.config_status()
        assert status["has_key"] is True
        assert status["api_key"] != "sk-or-v1-abcdef1234567890"
        assert "…" in status["api_key"]
        assert status["api_key"].startswith("sk-or-") and status["api_key"].endswith(
            "7890"
        )
        assert setup.submitted_key_is_mask(
            status["api_key"], "sk-or-v1-abcdef1234567890"
        )
        assert not setup.submitted_key_is_mask(
            "sk-or-v1-abcdef1234567890", "sk-or-v1-abcdef1234567890"
        ), "a real key is never its own mask"
    print("PASS config_status masks the stored key")


def test_wizard_save_keeps_stored_key_when_mask_round_trips():
    from fastapi.testclient import TestClient

    from syna import server

    with temp_data_home() as home:
        env_path = home / ".env"
        env_path.write_text(
            "OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890\nMODEL=old-model\n"
        )
        from syna.config import get_env, load_config

        get_env.cache_clear()
        load_config.cache_clear()
        try:
            client = TestClient(server.app)
            response = client.post(
                "/setup/api/config",
                json={
                    "provider": "openrouter",
                    "api_key": "sk-or-…7890",
                    "model": "m",
                },
            )
            assert response.status_code == 200
            saved = env_path.read_text(encoding="utf-8")
            assert "OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890" in saved, (
                "the masked placeholder must keep the stored key"
            )
            assert "MODEL=m" in saved
        finally:
            get_env.cache_clear()
            load_config.cache_clear()
    print("PASS the wizard keeps the stored key when the mask round-trips")


def test_wizard_rejects_an_ellipsis_value_that_is_not_the_mask():
    """A pasted value with a stray ellipsis is a bad key, not 'keep it'.

    Substring-matching any ellipsis would silently keep the stored key
    while the user believes a new one was saved; exact-match sends this
    to the prefix validation instead.
    """
    from fastapi.testclient import TestClient

    from syna import server

    with temp_data_home() as home:
        env_path = home / ".env"
        env_path.write_text(
            "OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890\nMODEL=old-model\n"
        )
        from syna.config import get_env, load_config

        get_env.cache_clear()
        load_config.cache_clear()
        try:
            client = TestClient(server.app)
            response = client.post(
                "/setup/api/config",
                json={
                    "provider": "openrouter",
                    "api_key": "…sk-or-v1-abcdef1234567890",
                    "model": "m",
                },
            )
            assert response.status_code == 400
            saved = env_path.read_text(encoding="utf-8")
            assert "OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890" in saved, (
                "a rejected key must not be written"
            )
        finally:
            get_env.cache_clear()
            load_config.cache_clear()
    print("PASS an ellipsis value that is not the mask is rejected as a bad key")


def test_wizard_save_still_requires_a_key_when_none_stored():
    from fastapi.testclient import TestClient

    from syna import server

    with temp_data_home():
        from syna.config import get_env, load_config

        get_env.cache_clear()
        load_config.cache_clear()
        try:
            client = TestClient(server.app)
            response = client.post(
                "/setup/api/config",
                json={"provider": "openrouter", "api_key": "", "model": "m"},
            )
            assert response.status_code == 400
        finally:
            get_env.cache_clear()
            load_config.cache_clear()
    print("PASS a first-run wizard still requires a real key")


# --- settings endpoint --------------------------------------------------------


def test_settings_save_rejects_unknown_config_keys():
    from syna import server

    written = []
    original_write = server.setup.write_env_file
    server.setup.write_env_file = lambda updates: written.append(updates)
    try:
        request = server.SettingsUpdateRequest(
            env={}, config={"server_host": "0.0.0.0"}
        )
        try:
            import asyncio

            asyncio.run(server.save_settings(request))
        except server.HTTPException as exc:
            assert exc.status_code == 400
        else:
            raise AssertionError("a security-relevant config key was accepted")
        assert not written, "a rejected settings save must not write anything"
    finally:
        server.setup.write_env_file = original_write
    print("PASS save_settings refuses unknown config keys")


def test_settings_save_validates_the_output_limit():
    """The API is open to more than the modal: junk must not reach disk.

    A non-numeric output limit persisted today crashes every tool batch
    tomorrow (int() on the value inside the parser); zero or negative
    silently means "unbounded". The save rejects all of them, and a
    valid number or null (auto) goes through.
    """
    import asyncio

    from syna import config, server

    captured = {}
    original_save = config.save_config
    config.save_config = lambda updates: captured.update(config=updates)
    try:
        for bad in ("banana", "12000", True, 0, -5):
            request = server.SettingsUpdateRequest(
                env={}, config={"max_command_output_chars": bad}
            )
            try:
                asyncio.run(server.save_settings(request))
            except server.HTTPException as exc:
                assert exc.status_code == 400, f"{bad!r} must be rejected"
            else:
                raise AssertionError(f"{bad!r} was accepted")
        for bad_float in (float("nan"), float("inf"), float("-inf")):
            request = server.SettingsUpdateRequest(
                env={}, config={"max_command_output_chars": bad_float}
            )
            try:
                asyncio.run(server.save_settings(request))
            except server.HTTPException as exc:
                assert exc.status_code == 400, f"{bad_float!r} must be rejected"
            else:
                raise AssertionError(f"{bad_float!r} was accepted")
        assert not captured, "a rejected settings save must not write anything"

        for good in (12000, None):
            request = server.SettingsUpdateRequest(
                env={}, config={"max_command_output_chars": good}
            )
            result = asyncio.run(server.save_settings(request))
            assert result == {"status": "ok", "restarting": True}, good
            assert captured["config"]["max_command_output_chars"] == good, good
    finally:
        config.save_config = original_save
    print("PASS save_settings validates the output limit")


def test_settings_save_treats_the_masked_key_as_keep_existing():
    import asyncio

    from syna import config, server

    captured = {}

    def fake_write_env_file(updates):
        captured["env"] = updates

    original_write = server.setup.write_env_file
    original_save = config.save_config
    original_reset = server._reset_browser
    original_restart = server._spawn_restart
    server.setup.write_env_file = fake_write_env_file
    config.save_config = lambda updates: captured.setdefault("config", updates)
    server._reset_browser = lambda: None
    server._spawn_restart = lambda: None
    try:
        with temp_data_home() as home:
            (home / ".env").write_text("OPENROUTER_API_KEY=sk-or-v1-abcdef1234567890\n")
            request = server.SettingsUpdateRequest(
                env={"api_key": "sk-or-…7890", "model": "new-model"},
                config={"max_steps_per_turn": 50},
            )
            result = asyncio.run(server.save_settings(request))
            assert result == {"status": "ok", "restarting": True}
            assert "OPENROUTER_API_KEY" not in captured["env"], (
                "the masked placeholder must not overwrite or clear the key"
            )
            assert captured["env"]["MODEL"] == "new-model"
            assert captured["config"]["max_steps_per_turn"] == 50
    finally:
        server.setup.write_env_file = original_write
        config.save_config = original_save
        server._reset_browser = original_reset
        server._spawn_restart = original_restart
    print("PASS the settings modal keeps the stored key via the mask")


# --- upload containment --------------------------------------------------------


class StubRecord:
    """SessionRecord stand-in for the upload endpoint."""

    def __init__(self):
        self.session = SimpleNamespace(
            runtime_key="smoke-key",
            notify_file_upload=lambda name, path: None,
        )
        self.pushed = []

    def push(self, event):
        self.pushed.append(event)

    def wait_for_container(self):
        pass


def test_unleashed_upload_refuses_dest_outside_the_workspace(monkeypatch):
    from fastapi.testclient import TestClient

    from syna import server

    stub = StubRecord()
    monkeypatch.setattr(server, "AUTH_TOKEN", None)
    monkeypatch.setattr(server, "get_or_create_session", lambda client_id: stub)
    with (
        tempfile.TemporaryDirectory(prefix="syna-upload-smoke-") as root,
        unleashed_mode(root),
    ):
        client = TestClient(server.app)
        refused = client.post(
            "/api/upload/smoke",
            files={"file": ("note.txt", b"hello")},
            params={"dest": "../escape"},
        )
        assert refused.status_code == 400
        assert not (Path(root).parent / "escape" / "note.txt").exists()

        allowed = client.post(
            "/api/upload/smoke",
            files={"file": ("note.txt", b"hello")},
            params={"dest": "sub"},
        )
        assert allowed.status_code == 200
        assert (Path(root) / "sub" / "note.txt").read_bytes() == b"hello"
    print("PASS unleashed uploads stay inside the workspace")


def test_upload_size_cap(monkeypatch):
    from fastapi.testclient import TestClient

    from syna import server

    stub = StubRecord()
    monkeypatch.setattr(server, "AUTH_TOKEN", None)
    monkeypatch.setattr(server, "get_or_create_session", lambda client_id: stub)
    monkeypatch.setattr(server, "MAX_UPLOAD_BYTES", 10)
    with unleashed_mode(tempfile.mkdtemp(prefix="syna-size-smoke-")):
        client = TestClient(server.app)
        response = client.post(
            "/api/upload/smoke",
            files={"file": ("big.bin", b"x" * 11)},
        )
        assert response.status_code == 413
    print("PASS oversized uploads are refused by the size cap")


# --- config guards --------------------------------------------------------------


def test_config_file_names_cannot_escape_the_data_home():
    from syna import config

    with temp_data_home():
        from syna import paths

        home = paths.get_data_home()
        escaped = config._contained_data_home_path("../evil.log", "syna.log")
        assert escaped == home / "syna.log"
        nested = config._contained_data_home_path("logs/inner.log", "syna.log")
        assert nested == home / "logs" / "inner.log"
    print("PASS config-controlled log names stay inside the data home")


def test_session_dump_path_cannot_escape_the_data_home():
    import json

    from syna import config

    with temp_data_home() as home:
        (home / "config.json").write_text(
            json.dumps({"session_dump_file": "../evil.json"}), encoding="utf-8"
        )
        from syna import paths

        paths.get_data_home.cache_clear()
        config.load_config.cache_clear()
        try:
            escaped = config.get_session_dump_path()
            assert escaped.resolve() == (home / "message-session-log.json").resolve(), (
                "a ../ dump name must fall back to the default"
            )
        finally:
            paths.get_data_home.cache_clear()
            config.load_config.cache_clear()
    print("PASS config-controlled dump names stay inside the data home")


def test_save_config_backs_up_an_unreadable_config(caplog=None):
    import json

    from syna import config

    with temp_data_home() as home:
        config_path = home / "config.json"
        broken = '{"voice_enabled": fals'
        config_path.write_text(broken, encoding="utf-8")
        config.save_config({"max_steps_per_turn": 50})
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        assert saved["max_steps_per_turn"] == 50
        backup = home / "config.json.bad"
        assert backup.is_file()
        assert backup.read_text(encoding="utf-8") == broken
    print("PASS save_config keeps a .bad copy of an unreadable config")


def test_setup_check_cache_hits_and_invalidates(monkeypatch):
    from syna import setup

    calls = []

    def fake_status():
        calls.append(1)
        return {
            "has_key": False,
            "has_model": False,
            "base_url": "",
            "model": "",
            "needs_key": True,
        }

    monkeypatch.setattr(setup, "config_status", fake_status)
    monkeypatch.setattr(
        setup, "detect_engine", lambda: setup.DetectResult("engine", True)
    )
    setup.reset_setup_check_cache()
    with temp_data_home():
        first = setup.setup_incomplete()
        second = setup.setup_incomplete()
        assert first is True and second is True
        assert len(calls) == 1, "the TTL cache must serve repeat requests"
        setup.write_env_file({"MODEL": "m", "OPENROUTER_API_KEY": "sk-or-v1-x"})
        setup.setup_incomplete()
        assert len(calls) == 2, "an .env write must invalidate the cache"
    print("PASS the setup check caches and invalidates on .env writes")


# --- protocol / capabilities ----------------------------------------------------


def test_tool_signature_metadata_is_cached():
    from syna.protocol.parse import _tool_signatures

    first = _tool_signatures()
    second = _tool_signatures()
    assert first is second, "the AST parse must be cached, not per call"
    assert "execute_command" in first
    print("PASS tool signature metadata is cached across calls")


def test_browser_truncate_caps_newline_free_text():
    from syna.capabilities.browser import BrowserSession

    session = SimpleNamespace(max_chars=100)
    text = "x" * 300
    truncated = BrowserSession._truncate(session, text)
    assert len(truncated) < 200, "minified text must be capped at the limit"
    assert "truncated" in truncated

    lines = "\n".join(f"line {i}" for i in range(100))
    line_truncated = BrowserSession._truncate(session, lines)
    assert line_truncated.count("\n") >= 1
    assert "more lines truncated" in line_truncated
    print("PASS browser output truncation caps newline-free text")


def test_compaction_prompt_word_boundary_rewrite():
    from syna.protocol.compaction import load_compaction_prompt
    from syna.runtime import configure_runtime

    configure_runtime(True)
    try:
        prompt = load_compaction_prompt()
        # The bundled prompt contains standalone "pod" four times; the
        # unleashed rewrite replaces the whole word without mangling
        # words that merely contain it.
        assert "hostman" not in prompt and "ehosts" not in prompt
        assert "on the host" in prompt, "inside the pod -> on the host"
        assert "the launch directory" not in prompt or "/workspace" in prompt
    finally:
        configure_runtime(False)
    print("PASS the compaction prompt rewrite keeps whole words intact")


# --- CLI exit teardown ----------------------------------------------------------


class StubSession:
    """AgentSession stand-in that records lifecycle calls."""

    def __init__(self):
        self.calls = []
        self.turn_started = threading.Event()
        self.turn_release = threading.Event()

    def clear_cancel(self):
        self.calls.append("clear")

    def cancel(self, reason="user interrupt"):
        self.calls.append(("cancel", reason))

    def run_turn(self, text, rewind=None):
        pass

    def close(self):
        self.calls.append("close")


def test_registry_exit_runs_teardown_before_exiting():
    """`/exit` through the command registry must not skip the shutdown."""
    from syna.conversation.terminal import TerminalChat, TerminalSession

    said = []
    session = StubSession()
    conversation = TerminalSession(session, notify=said.append)
    chat = TerminalChat(
        terminal=conversation,
        conversation_factory=lambda: TerminalSession(StubSession(), notify=said.append),
        say=said.append,
        read_line=iter(["/exit"]).__next__,
    )
    chat._commands.pop("exit", None)
    try:
        chat.run()
    except SystemExit:
        pass
    else:
        raise AssertionError("the registry exit must still exit the process")
    assert "close" in session.calls, "teardown must run before the exit"
    print("PASS /exit through the registry tears the session down first")


def main():
    """Run the hardening smoke suite."""
    run_suite(
        [
            test_config_status_masks_the_stored_api_key,
            test_wizard_save_keeps_stored_key_when_mask_round_trips,
            test_wizard_rejects_an_ellipsis_value_that_is_not_the_mask,
            test_wizard_save_still_requires_a_key_when_none_stored,
            test_settings_save_rejects_unknown_config_keys,
            test_settings_save_validates_the_output_limit,
            test_settings_save_treats_the_masked_key_as_keep_existing,
            test_unleashed_upload_refuses_dest_outside_the_workspace,
            test_upload_size_cap,
            test_config_file_names_cannot_escape_the_data_home,
            test_session_dump_path_cannot_escape_the_data_home,
            test_save_config_backs_up_an_unreadable_config,
            test_setup_check_cache_hits_and_invalidates,
            test_tool_signature_metadata_is_cached,
            test_browser_truncate_caps_newline_free_text,
            test_compaction_prompt_word_boundary_rewrite,
            test_registry_exit_runs_teardown_before_exiting,
        ]
    )


if __name__ == "__main__":
    main()
