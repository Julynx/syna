"""Settings API coverage for the Permissions section."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna import config, server
from syna.permissions import DEFAULT_TOOL_PERMISSIONS


def test_settings_return_and_save_shared_tool_policies(monkeypatch):
    """Settings expose Ask defaults and persist validated shared policies."""
    settings = server.get_settings()
    assert settings["config"]["tool_permissions"] == DEFAULT_TOOL_PERMISSIONS
    assert {tool["name"] for tool in settings["permission_tools"]} == set(
        DEFAULT_TOOL_PERMISSIONS
    )

    captured = {}
    monkeypatch.setattr(server.setup, "write_env_file", lambda updates: None)
    monkeypatch.setattr(
        config,
        "save_config",
        lambda updates: captured.update(updates),
    )
    monkeypatch.setattr(server, "_reset_browser", lambda: None)
    monkeypatch.setattr(server, "_spawn_restart", lambda: None)
    updated = dict(DEFAULT_TOOL_PERMISSIONS)
    updated["execute_command"] = "allow"
    request = server.SettingsUpdateRequest(env={}, config={"tool_permissions": updated})
    result = asyncio.run(server.save_settings(request))
    assert result == {"status": "ok", "restarting": True}
    assert captured["tool_permissions"]["execute_command"] == "allow"

    invalid = dict(DEFAULT_TOOL_PERMISSIONS)
    invalid["execute_command"] = "sometimes"
    request = server.SettingsUpdateRequest(env={}, config={"tool_permissions": invalid})
    try:
        asyncio.run(server.save_settings(request))
    except server.HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("Invalid permission policy was accepted.")


def main():
    """Run the settings permission test suite."""
    run_suite([test_settings_return_and_save_shared_tool_policies])


if __name__ == "__main__":
    main()
