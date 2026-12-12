"""Tests for the filesystem layout and the first-run setup logic."""

import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))

from _runner import run_suite

from syna import paths
from syna import setup as setup_module
from syna.config import read_asset_text


def test_bundled_assets_resolve():
    text = read_asset_text("verifier_prompt.md")
    assert "red-team" in text
    assert paths.asset_path("vendor").is_dir()
    assert paths.asset_path("chat.html").is_file()


def test_bundled_config_carries_direct_indexed_keys():
    """Keys the code indexes directly must exist in the bundled config.

    A missing key here does not crash `load_config` (the merge fills
    absent keys), but direct indexing like `config["retry"]` and
    feature switches with no fallback constant depend on the bundled
    file carrying them; this guards renames and accidental drops.
    """
    bundled = json.loads(read_asset_text("config.json"))
    assert "retry" in bundled
    assert "initial_interval_ms" in bundled["retry"]
    assert "max_elapsed_time_ms" in bundled["retry"]
    assert "max_steps_per_turn" in bundled
    assert "enable_compaction" in bundled
    assert "tool_permissions" in bundled


def test_load_config_merges_defaults_under_user_values():
    """Upgrades reach old installs: missing keys get defaults, user wins."""
    from syna.config import load_config

    home_override = tempfile.mkdtemp(prefix="syna-merge-")
    bundled = json.loads(read_asset_text("config.json"))
    user_config = {
        "model": "user/custom-model",
        "retry": {"max_elapsed_time_ms": 999},
    }
    (Path(home_override) / "config.json").write_text(
        json.dumps(user_config), encoding="utf-8"
    )
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    load_config.cache_clear()
    try:
        merged = load_config()
        assert merged["model"] == "user/custom-model", "user values must win"
        assert "retry" in merged, (
            "an old config.json missing a new required key must still"
            " receive the bundled default (create_model_client indexes"
            " config['retry'] directly)"
        )
        assert merged["retry"]["max_elapsed_time_ms"] == 999, (
            "the user's nested override must survive the merge"
        )
        assert (
            merged["retry"]["initial_interval_ms"]
            == bundled["retry"]["initial_interval_ms"]
        ), "retry keys the user did not set keep their bundled values"
        assert merged["max_steps_per_turn"] == bundled["max_steps_per_turn"], (
            "keys absent from the user's file appear with bundled values"
        )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        load_config.cache_clear()


def test_data_home_respects_syna_home_override(monkeypatch):
    home_override = tempfile.mkdtemp(prefix="syna-home-")
    paths.get_data_home.cache_clear()
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    try:
        home = paths.get_data_home()
        assert home == Path(home_override)
        assert (home / "config.json").is_file(), "first run seeds the defaults"
        seeded = (home / "config.json").read_text(encoding="utf-8")
        assert "max_steps_per_turn" in seeded
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()


def test_repo_checkout_uses_repo_root():
    paths.get_data_home.cache_clear()
    previous = os.environ.pop("SYNA_HOME", None)
    try:
        assert paths.get_data_home() == paths.get_project_root()
    finally:
        if previous is not None:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()


def test_endpoint_needs_key_matrix():
    assert setup_module.endpoint_needs_key("")  # default = OpenRouter
    assert setup_module.endpoint_needs_key("https://api.openai.com/v1")
    assert not setup_module.endpoint_needs_key("http://localhost:11434/v1")
    assert not setup_module.endpoint_needs_key("http://127.0.0.1:1234/v1")


def test_setup_incomplete_matrix(monkeypatch):
    monkeypatch.setattr(
        setup_module,
        "config_status",
        lambda: {
            "has_key": True,
            "has_model": True,
            "base_url": "",
            "model": "m",
            "needs_key": True,
        },
    )
    monkeypatch.setattr(
        setup_module, "detect_engine", lambda: setup_module.DetectResult("engine", True)
    )
    setup_module.reset_setup_check_cache()
    assert not setup_module.setup_incomplete()

    monkeypatch.setattr(
        setup_module,
        "detect_engine",
        lambda: setup_module.DetectResult("engine", False),
    )
    setup_module.reset_setup_check_cache()
    assert setup_module.setup_incomplete(), "a missing engine sends the wizard"

    monkeypatch.setattr(
        setup_module,
        "config_status",
        lambda: {
            "has_key": False,
            "has_model": True,
            "base_url": "",
            "model": "m",
            "needs_key": True,
        },
    )
    monkeypatch.setattr(
        setup_module, "detect_engine", lambda: setup_module.DetectResult("engine", True)
    )
    setup_module.reset_setup_check_cache()
    assert setup_module.setup_incomplete(), "a missing key sends the wizard"

    monkeypatch.setattr(
        setup_module,
        "config_status",
        lambda: {
            "has_key": False,
            "has_model": True,
            "base_url": "http://localhost:11434/v1",
            "model": "m",
            "needs_key": False,
        },
    )
    setup_module.reset_setup_check_cache()
    assert not setup_module.setup_incomplete(), "local endpoints need no key"


def test_write_env_file_merges_and_clears_cache(monkeypatch):
    home_override = Path(tempfile.mkdtemp(prefix="syna-home-"))
    paths.get_data_home.cache_clear()
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = str(home_override)
    try:
        from syna.config import get_env

        env_path = setup_module.write_env_file(
            {"OPENROUTER_API_KEY": "sk-test", "MODEL": "m1"}
        )
        assert env_path == home_override / ".env"
        assert "OPENROUTER_API_KEY=sk-test" in env_path.read_text(encoding="utf-8")
        assert get_env()["MODEL"] == "m1"

        setup_module.write_env_file({"MODEL": "m2"})
        assert get_env()["OPENROUTER_API_KEY"] == "sk-test", "merges, not replaces"
        assert get_env()["MODEL"] == "m2"

        setup_module.write_env_file({"MODEL": "", "OPENROUTER_API_KEY": ""})
        assert "MODEL" not in get_env(), "an empty value deletes the key"
        assert "OPENROUTER_API_KEY" not in get_env()
        assert "MODEL=" not in env_path.read_text(encoding="utf-8")
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()

        from syna.config import get_env

        get_env.cache_clear()


def test_provider_presets_are_complete():
    for preset in setup_module.PROVIDERS.values():
        assert preset["name"] and preset["base_url"].startswith("http")
        assert preset["model"]
        if preset["needs_key"]:
            assert preset["keys_url"].startswith("https")
            assert preset["key_prefix"], "the key-shape guard needs a prefix"
    openrouter = setup_module.PROVIDERS["openrouter"]
    assert "openrouter.ai/api/v1" in openrouter["base_url"]
    assert "Most tested" not in openrouter["name"], "UI suffix lives in the label"

    from syna.config import (
        DEFAULT_IMAGE_MODEL,
        DEFAULT_MODEL,
        DEFAULT_STT_MODEL,
        DEFAULT_TTS_MODEL,
        DEFAULT_TTS_VOICE,
    )

    assert openrouter["model"] == DEFAULT_MODEL
    assert openrouter["stt_model"] == DEFAULT_STT_MODEL
    assert openrouter["tts_model"] == DEFAULT_TTS_MODEL
    assert openrouter["tts_voice"] == DEFAULT_TTS_VOICE
    assert openrouter["image_model"] == DEFAULT_IMAGE_MODEL


def test_detection_reports_data_not_exceptions():
    result = setup_module.detect_all()
    assert result["platform"] == sys.platform
    for name in ("wsl", "podman", "docker"):
        assert isinstance(result[name]["found"], bool)
    assert result["issues_url"].endswith("/issues")


def test_install_failure_is_returned_not_raised(monkeypatch):
    monkeypatch.setattr(setup_module.shutil, "which", lambda name: None)
    ok, log = setup_module.install_podman()
    assert not ok
    assert log


def test_setup_wizard_page_served_when_incomplete(monkeypatch):
    from fastapi.testclient import TestClient

    from syna import server

    monkeypatch.setattr(server, "AUTH_TOKEN", None)
    monkeypatch.setattr(server.setup, "setup_incomplete", lambda: True)
    client = TestClient(server.app)

    response = client.get("/setup", follow_redirects=False)
    assert response.status_code == 200
    assert "setup-window" in response.text

    redirected = client.get("/", follow_redirects=False)
    assert redirected.status_code in (307, 302)
    assert redirected.headers["location"] == "/setup"

    monkeypatch.setattr(server.setup, "setup_incomplete", lambda: False)
    flipped = client.get("/setup", follow_redirects=False)
    assert flipped.status_code in (307, 302), "complete setup leaves the wizard"


def test_setup_api_endpoints(monkeypatch):
    from fastapi.testclient import TestClient

    from syna import server
    from syna.config import get_env

    home_override = tempfile.mkdtemp(prefix="syna-home-")
    paths.get_data_home.cache_clear()
    get_env.cache_clear()
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    monkeypatch.setattr(server, "AUTH_TOKEN", None)
    monkeypatch.setattr(
        server.setup,
        "detect_all",
        lambda: {"platform": "test", "podman": {"found": True}},
    )
    client = TestClient(server.app)
    try:
        detect = client.get("/setup/api/detect")
        assert detect.status_code == 200
        assert detect.json()["platform"] == "test"

        unknown = client.post("/setup/api/install/not-a-dep")
        assert unknown.status_code == 404

        config = client.post(
            "/setup/api/config",
            json={"provider": "openrouter", "api_key": "", "model": "m"},
        )
        assert config.status_code == 400, "OpenRouter requires a key"

        malformed = client.post(
            "/setup/api/config",
            json={"provider": "openrouter", "api_key": "TzMlMtWQshort", "model": "m"},
        )
        assert malformed.status_code == 400, "a key with the wrong shape is rejected"

        wellformed = client.post(
            "/setup/api/config",
            json={
                "provider": "openrouter",
                "api_key": "sk-or-v1-" + "a" * 64,
                "model": "m",
            },
        )
        assert wellformed.status_code == 200, "a correctly shaped key is accepted"

        custom = client.post(
            "/setup/api/config",
            json={"provider": "custom", "base_url": "not-a-url", "model": "m"},
        )
        assert custom.status_code == 400

        ok = client.post(
            "/setup/api/config",
            json={"provider": "ollama", "api_key": "", "model": "llama3.2"},
        )
        assert ok.status_code == 200
        written = (Path(home_override) / ".env").read_text(encoding="utf-8")
        assert "BASE_URL=http://localhost:11434/v1" in written
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        get_env.cache_clear()


class _FakeRegistryKey:
    """Context-manager stand-in for a winreg key handle."""

    def __init__(self, value):
        self._value = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_refresh_path_merges_registry_entries(monkeypatch):
    """Entries an installer writes to the registry PATH become visible.

    This is the regression lock for the wizard's install flow: a
    winget-driven install updates the registry, not the running process,
    so detection must re-read the registry to see the new engine.
    """
    if sys.platform != "win32":
        return
    user_dir = tempfile.mkdtemp(prefix="syna-path-user-")
    machine_dir = tempfile.mkdtemp(prefix="syna-path-machine-")
    values = {
        ("HKCU", "Environment"): "%SYNA_TEST_NEW%",
        (
            "HKLM",
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        ): machine_dir,
    }
    fake = type(sys)("winreg")
    fake.HKEY_CURRENT_USER = "HKCU"
    fake.HKEY_LOCAL_MACHINE = "HKLM"
    fake.OpenKey = lambda root, subkey: _FakeRegistryKey(values[(root, subkey)])
    fake.QueryValueEx = lambda key, name: (key._value, None)
    fake.ExpandEnvironmentStrings = lambda raw: raw.replace("%SYNA_TEST_NEW%", user_dir)
    monkeypatch.setitem(sys.modules, "winreg", fake)

    previous = os.environ["PATH"]
    try:
        setup_module._refresh_path()
        entries = os.environ["PATH"].split(os.pathsep)
        assert user_dir in entries, "user PATH entry merged and expanded"
        assert machine_dir in entries, "machine PATH entry merged"
        assert "%SYNA_TEST_NEW%" not in entries

        setup_module._refresh_path()
        refreshed = os.environ["PATH"].split(os.pathsep)
        assert refreshed.count(user_dir) == 1, "refresh is idempotent"
        assert refreshed == entries, "second refresh adds nothing"
    finally:
        os.environ["PATH"] = previous


def test_windows_engine_install_verdict(monkeypatch):
    """The install verdict comes from detection, not winget's exit code.

    winget exits non-zero for the localized "already installed, no
    update" case, which must not surface as a failed installation.
    """
    if sys.platform != "win32":
        return
    localized_no_update = "Se encontró un paquete existente ya instalado."
    monkeypatch.setattr(
        setup_module, "_winget", lambda package_id: (False, localized_no_update)
    )
    installed = setup_module.DetectResult("podman", True, "podman version 5.4.0")
    ok, detail = setup_module._windows_engine_install(
        "RedHat.Podman", lambda: installed
    )
    assert ok, "an engine present after the run is a success"
    assert detail == "podman version 5.4.0"

    missing = setup_module.DetectResult("podman", False, "not found on PATH")
    ok, tail = setup_module._windows_engine_install("RedHat.Podman", lambda: missing)
    assert not ok, "no engine and a failed winget is a failure"
    assert tail == localized_no_update, "the winget log reaches the wizard"


def test_sanity_check_requires_a_reachable_engine(monkeypatch):
    """A runnable engine binary is not enough: the endpoint must answer.

    `podman --version` succeeds even with no machine initialized, which
    once let users into the chat only to fail their first tool call.
    """
    monkeypatch.setattr(
        setup_module, "detect_engine", lambda: setup_module.DetectResult("podman", True)
    )

    class _FakeChat:
        def send(self, model, messages, max_tokens, http_headers=None):
            pass

    class _FakeClient:
        chat = _FakeChat()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    from syna import state as state_module
    from syna.conversation import session as session_module

    class _FakeChat:
        def send(self, model, messages, max_tokens, http_headers=None):
            pass

    class _FakeClient:
        chat = _FakeChat()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(session_module, "create_model_client", lambda: _FakeClient())
    monkeypatch.setattr(session_module, "load_base_url", lambda: "http://test")

    ready = []
    monkeypatch.setattr(state_module, "ensure_engine_ready", lambda: ready.append(True))
    results = setup_module.sanity_check()
    assert results["engine"]["ok"]
    assert ready, "the sanity check verifies the engine endpoint"
    assert results["endpoint"]["ok"]

    class _RejectedChat:
        def send(self, model, messages, max_tokens, http_headers=None):
            raise RuntimeError("Missing Authentication header")

    class _RejectedClient:
        chat = _RejectedChat()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        session_module, "create_model_client", lambda: _RejectedClient()
    )
    rejected = setup_module.sanity_check()
    assert not rejected["endpoint"]["ok"]
    assert rejected["endpoint"]["detail"] == (
        "the API key, please review it and try again."
    ), "a provider 401 becomes short, actionable guidance"
    assert rejected["endpoint"]["raw"] == "Missing Authentication header", (
        "the raw provider response stays in the diagnostics field"
    )

    def _broken():
        raise RuntimeError("no pipe available")

    monkeypatch.setattr(state_module, "ensure_engine_ready", _broken)
    failed = setup_module.sanity_check()
    assert not failed["engine"]["ok"]
    assert "no pipe available" in failed["engine"]["detail"]
    assert failed["endpoint"]["detail"] == "Skipped: the engine is not reachable."
    assert not failed["endpoint"]["ok"]


def test_ensure_engine_ready_delegates_to_bollard(monkeypatch):
    """Readiness is bollard's discovery running end to end."""
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            calls.append("constructed")

        def close(self):
            calls.append("closed")

    import syna.state

    monkeypatch.setattr(syna.state, "DockerClient", FakeClient)
    syna.state.ensure_engine_ready()
    assert calls == ["constructed", "closed"]


def test_init_docker_client_recovers_from_failure(monkeypatch):
    """A failed client construction must not brick initialization.

    This is the regression behind "Docker client is already
    initialized.": the init state was marked before the constructor
    finished, so a failure left every later call erroring forever.
    """
    import syna.state as state_module

    saved = (
        state_module._exit_stack,
        state_module.client,
        state_module._global_container,
    )
    state_module._exit_stack = None
    state_module.client = None
    state_module._global_container = None

    class _FakeEngine:
        def __init__(self):
            state["attempts"] += 1
            if state["attempts"] == 1:
                raise FileNotFoundError("no endpoint yet")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    state = {"attempts": 0}
    monkeypatch.setattr(state_module, "DockerClient", _FakeEngine)
    try:
        raised = False
        try:
            state_module.init_docker_client()
        except FileNotFoundError:
            raised = True
        assert raised, "the constructor's failure surfaces"
        assert state_module.client is None, "failure leaves nothing behind"
        assert state_module._exit_stack is None

        state_module.init_docker_client()
        assert state_module.client is not None, "the next call retries cleanly"
        assert state["attempts"] == 2
    finally:
        if state_module._exit_stack is not None:
            state_module._exit_stack.close()
        (
            state_module._exit_stack,
            state_module.client,
            state_module._global_container,
        ) = saved


def test_init_docker_client_serializes_concurrent_calls(monkeypatch):
    """Concurrent sessions wait for one bring-up instead of racing it."""
    import syna.state as state_module

    saved = (
        state_module._exit_stack,
        state_module.client,
        state_module._global_container,
    )
    state_module._exit_stack = None
    state_module.client = None
    state_module._global_container = None

    constructed = []

    class _SlowEngine:
        def __init__(self):
            constructed.append(True)
            time.sleep(0.4)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(state_module, "DockerClient", _SlowEngine)

    def _init():
        state_module.init_docker_client()

    threads = [threading.Thread(target=_init) for _ in range(3)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert len(constructed) == 1, "exactly one bring-up runs"
        assert state_module.client is not None
    finally:
        if state_module._exit_stack is not None:
            state_module._exit_stack.close()
        (
            state_module._exit_stack,
            state_module.client,
            state_module._global_container,
        ) = saved


def test_config_migration_repairs_a_stale_default():
    """A pre-versioning config.json with the old seeded 5m TTL is upgraded once.

    The merge alone cannot flip a default for existing installs: the
    seeded `"anthropic_cache_ttl": "5m"` wins over the bundled `"1h"`
    forever. The migration treats the exact old default as stale, so
    2.0.15-era files reach the new TTL, the retired `elide_min_chars`
    key is dropped, and a version stamp keeps the work one-time.
    """
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-")
    user_config = {
        "anthropic_cache_ttl": "5m",
        "elide_min_chars": 400,
    }
    config_path = Path(home_override) / "config.json"
    config_path.write_text(json.dumps(user_config), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["anthropic_cache_ttl"] == "1h", (
            "the stale seeded 5m must not mask the new 1h default"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert on_disk["anthropic_cache_ttl"] == "1h", "persisted, not just merged"
        assert "elide_min_chars" not in on_disk, "the retired key is dropped"
        assert on_disk["config_version"] == config_module.CONFIG_VERSION

        versioned = {"config_version": 2, "anthropic_cache_ttl": "5m"}
        config_path.write_text(json.dumps(versioned), encoding="utf-8")
        config_module.load_config.cache_clear()
        merged = config_module.load_config()
        assert merged["anthropic_cache_ttl"] == "5m", (
            "a versioned file's explicit 5m is a user choice, not a stale seed"
        )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_survives_a_failing_write(monkeypatch):
    """A read-only data home still gets corrected values for the process."""
    import json as json_module

    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-ro-")
    config_path = Path(home_override) / "config.json"
    config_path.write_text(json.dumps({"anthropic_cache_ttl": "5m"}), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()

    class WriteFailingJson:
        """The real parser; the persist step raises like a read-only disk."""

        load = staticmethod(json_module.load)

        @staticmethod
        def dump(*args, **kwargs):
            raise OSError("read-only data home")

    monkeypatch.setattr(config_module, "json", WriteFailingJson)
    try:
        merged = config_module.load_config()
        assert merged["anthropic_cache_ttl"] == "1h", (
            "the migration applies in memory even when it cannot persist"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert on_disk["anthropic_cache_ttl"] == "5m", (
            "the unpersisted file is untouched, and the next launch retries"
        )
    finally:
        config_module._pending_migration_notice = None
        config_module._migration_persist_failed = False
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_bumps_the_stale_model_request_timeout():
    """A v2-stamped file with the old 120 s timeout reaches the 200 s default.

    The 120 s read timeout dead-ended a real turn whose non-streaming
    response legitimately needed longer, so v3 treats a seeded 120000 as
    stale the same way v2 treated the seeded 5 m TTL. A different value
    is a deliberate user choice and survives.
    """
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-v3-")
    config_path = Path(home_override) / "config.json"
    stale = {"config_version": 2, "timeout_ms": 120000}
    config_path.write_text(json.dumps(stale), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["timeout_ms"] == config_module.DEFAULT_REQUEST_TIMEOUT_MS, (
            "the stale 120000 must not mask the new 200000 default"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert on_disk["timeout_ms"] == config_module.DEFAULT_REQUEST_TIMEOUT_MS, (
            "persisted, not just merged"
        )
        assert on_disk["config_version"] == config_module.CONFIG_VERSION

        chosen = {"config_version": 2, "timeout_ms": 300000}
        config_path.write_text(json.dumps(chosen), encoding="utf-8")
        config_module.load_config.cache_clear()
        merged = config_module.load_config()
        assert merged["timeout_ms"] == 300000, (
            "a user's explicit non-default timeout is a choice, not a stale seed"
        )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_bumps_the_stale_output_limit():
    """A seeded 40000 output limit becomes auto: 30% of the model window.

    Version 4 replaces the fixed `max_command_output_chars` seed with the
    dynamic budget. A different value is a deliberate user choice and
    survives, exactly like the v3 timeout migration.
    """
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-v4-")
    config_path = Path(home_override) / "config.json"
    stale = {"config_version": 3, "max_command_output_chars": 40000}
    config_path.write_text(json.dumps(stale), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["max_command_output_chars"] is None, (
            "the stale 40000 must not mask the dynamic default"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert "max_command_output_chars" not in on_disk, (
            "persisted: the user file drops the stale seed"
        )
        assert on_disk["config_version"] == config_module.CONFIG_VERSION

        chosen = {"config_version": 3, "max_command_output_chars": 12000}
        config_path.write_text(json.dumps(chosen), encoding="utf-8")
        config_module.load_config.cache_clear()
        merged = config_module.load_config()
        assert merged["max_command_output_chars"] == 12000, (
            "a user's explicit non-default limit is a choice, not a stale seed"
        )

        # The seed's value in any numeric shape is the seed, not a choice:
        # a hand-copied string or float must not pin the old fixed budget.
        for stale_shape in ("40000", 40000.0):
            stale = {
                "config_version": 3,
                "max_command_output_chars": stale_shape,
            }
            config_path.write_text(json.dumps(stale), encoding="utf-8")
            config_module.load_config.cache_clear()
            merged = config_module.load_config()
            assert merged["max_command_output_chars"] is None, (
                f"the stale seed as {stale_shape!r} must become auto"
            )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_makes_the_recent_window_cap_auto():
    """A seeded 40000 recent-window cap becomes auto: 10% of the budget.

    Version 6 makes the cap scale with the model's context. A different
    value is a deliberate user choice and survives; the stale seed is
    dropped in any numeric shape, like the other migrated defaults.
    """
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-v6-")
    config_path = Path(home_override) / "config.json"
    stale = {"config_version": 5, "elide_keep_recent_tokens": 40000}
    config_path.write_text(json.dumps(stale), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["elide_keep_recent_tokens"] is None, (
            "the stale 40000 must not mask the dynamic cap"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert "elide_keep_recent_tokens" not in on_disk, (
            "persisted: the user file drops the stale seed"
        )
        assert on_disk["config_version"] == config_module.CONFIG_VERSION

        chosen = {"config_version": 5, "elide_keep_recent_tokens": 25000}
        config_path.write_text(json.dumps(chosen), encoding="utf-8")
        config_module.load_config.cache_clear()
        merged = config_module.load_config()
        assert merged["elide_keep_recent_tokens"] == 25000, (
            "a user's explicit non-default cap is a choice, not a stale seed"
        )

        for stale_shape in ("40000", 40000.0):
            stale = {"config_version": 5, "elide_keep_recent_tokens": stale_shape}
            config_path.write_text(json.dumps(stale), encoding="utf-8")
            config_module.load_config.cache_clear()
            merged = config_module.load_config()
            assert merged["elide_keep_recent_tokens"] is None, (
                f"the stale seed as {stale_shape!r} must become auto"
            )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_bumps_the_stale_keep_chars():
    """A seeded 200 elide_keep_chars becomes 400: structure-preserving.

    Version 5 raises the excerpt so a line-aware elision can keep the
    line count and numbering of a typical numbered read, which a
    400-character excerpt structurally cannot. A different value is a
    deliberate user choice and survives; the stale seed is dropped in
    any numeric shape, like the output-limit seed.
    """
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-v5-")
    config_path = Path(home_override) / "config.json"
    stale = {"config_version": 4, "elide_keep_chars": 200}
    config_path.write_text(json.dumps(stale), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["elide_keep_chars"] == 400, (
            "the stale 200 must not mask the new 400 default"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert "elide_keep_chars" not in on_disk, (
            "persisted: the user file drops the stale seed"
        )
        assert on_disk["config_version"] == config_module.CONFIG_VERSION

        chosen = {"config_version": 4, "elide_keep_chars": 150}
        config_path.write_text(json.dumps(chosen), encoding="utf-8")
        config_module.load_config.cache_clear()
        merged = config_module.load_config()
        assert merged["elide_keep_chars"] == 150, (
            "a user's explicit non-default keep_chars is a choice"
        )

        for stale_shape in ("200", 200.0):
            stale = {"config_version": 4, "elide_keep_chars": stale_shape}
            config_path.write_text(json.dumps(stale), encoding="utf-8")
            config_module.load_config.cache_clear()
            merged = config_module.load_config()
            assert merged["elide_keep_chars"] == 400, (
                f"the stale seed as {stale_shape!r} must become 400"
            )
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_bundled_config_ships_the_current_version_stamp():
    """The bundled defaults carry the current stamp so fresh seeds never migrate.

    paths.py seeds the data home by copying the bundled config.json
    verbatim, stamp included. A stale stamp there makes every fresh
    install run the migration once on first load: a pointless file
    rewrite and a "Migrated config.json" notice with no changes,
    contradicting the invariant documented on CONFIG_VERSION.
    """
    import syna.config as config_module

    bundled = config_module._bundled_defaults()
    assert bundled["config_version"] == config_module.CONFIG_VERSION, (
        "the bundled config.json must ship the current config_version"
    )


def test_config_migration_upgrades_a_pre_ttl_file():
    """A config predating the TTL key just gets the stamp and the default."""
    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-pre-")
    config_path = Path(home_override) / "config.json"
    config_path.write_text(json.dumps({"model": "user/custom"}), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()
    try:
        merged = config_module.load_config()
        assert merged["anthropic_cache_ttl"] == "1h", (
            "the bundled default applies through the merge alone"
        )
        on_disk = json.loads(config_path.read_text(encoding="utf-8"))
        assert on_disk["config_version"] == config_module.CONFIG_VERSION, (
            "the stamp lands even when nothing else needs changing"
        )
        assert "anthropic_cache_ttl" not in on_disk, (
            "the user file is never expanded with bundled values"
        )
        assert on_disk["model"] == "user/custom"
    finally:
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def test_config_migration_notice_reaches_the_syna_log(monkeypatch):
    """The deferred notice lands in the file log, not just this process."""
    import logging as logging_module

    import syna.config as config_module

    home_override = tempfile.mkdtemp(prefix="syna-migrate-log-")
    config_path = Path(home_override) / "config.json"
    config_path.write_text(json.dumps({"anthropic_cache_ttl": "5m"}), encoding="utf-8")
    previous = os.environ.get("SYNA_HOME")
    os.environ["SYNA_HOME"] = home_override
    paths.get_data_home.cache_clear()
    config_module.load_config.cache_clear()

    class CapturingHandler(logging_module.Handler):
        def __init__(self):
            super().__init__()
            self.records = []

        def emit(self, record):
            self.records.append(record.getMessage())

    capture = CapturingHandler()
    syna_logger = logging_module.getLogger("syna")
    syna_logger.addHandler(capture)
    try:
        config_module.load_config()
        assert config_module._pending_migration_notice is not None, (
            "the migration holds its notice for the file logger"
        )
        config_module.get_logger()
        assert any(
            f"Migrated config.json to version {config_module.CONFIG_VERSION}" in message
            and "anthropic_cache_ttl 5m -> 1h" in message
            for message in capture.records
        ), capture.records
        assert config_module._pending_migration_notice is None, (
            "the notice is emitted once"
        )
    finally:
        syna_logger.removeHandler(capture)
        if previous is None:
            os.environ.pop("SYNA_HOME", None)
        else:
            os.environ["SYNA_HOME"] = previous
        paths.get_data_home.cache_clear()
        config_module.load_config.cache_clear()


def main():
    run_suite(
        [
            test_bundled_assets_resolve,
            test_bundled_config_carries_direct_indexed_keys,
            test_config_migration_bumps_the_stale_output_limit,
            test_config_migration_bumps_the_stale_keep_chars,
            test_config_migration_makes_the_recent_window_cap_auto,
            test_bundled_config_ships_the_current_version_stamp,
            test_load_config_merges_defaults_under_user_values,
            test_config_migration_repairs_a_stale_default,
            test_config_migration_bumps_the_stale_model_request_timeout,
            test_config_migration_survives_a_failing_write,
            test_config_migration_upgrades_a_pre_ttl_file,
            test_config_migration_notice_reaches_the_syna_log,
            test_data_home_respects_syna_home_override,
            test_repo_checkout_uses_repo_root,
            test_endpoint_needs_key_matrix,
            test_setup_incomplete_matrix,
            test_write_env_file_merges_and_clears_cache,
            test_provider_presets_are_complete,
            test_detection_reports_data_not_exceptions,
            test_install_failure_is_returned_not_raised,
            test_refresh_path_merges_registry_entries,
            test_windows_engine_install_verdict,
            test_sanity_check_requires_a_reachable_engine,
            test_ensure_engine_ready_delegates_to_bollard,
            test_init_docker_client_recovers_from_failure,
            test_init_docker_client_serializes_concurrent_calls,
            test_setup_wizard_page_served_when_incomplete,
            test_setup_api_endpoints,
        ]
    )


if __name__ == "__main__":
    main()
