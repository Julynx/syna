"""Unit tests for Tailscale Serve remote access validation and identity checks."""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite
from fastapi.testclient import TestClient

from syna import server
from syna.remote_access import (
    REMOTE_OWNER_ENV,
    REMOTE_TRUSTED_PROXY_ENV,
    REMOTE_URL_ENV,
    load_remote_access,
)
from syna.server import SessionRecord

REMOTE_HOST = "laptop.tailnet.ts.net"
REMOTE_ORIGIN = f"https://{REMOTE_HOST}"
REMOTE_OWNER = "me@example.com"
LOCAL_HOST = {"Host": "127.0.0.1:8000"}


def _remote_access():
    return load_remote_access(
        {REMOTE_URL_ENV: REMOTE_ORIGIN, REMOTE_OWNER_ENV: REMOTE_OWNER}
    )


def _remote_proxy_access():
    return load_remote_access(
        {REMOTE_URL_ENV: REMOTE_ORIGIN, REMOTE_TRUSTED_PROXY_ENV: "1"}
    )


def _remote_headers(**extra):
    return {"Host": REMOTE_HOST, **extra}


def _make_ws_record():
    """A SessionRecord shell with just the connect path's needs."""
    record = SessionRecord.__new__(SessionRecord)
    record.event_log = []
    record.event_log_lock = threading.Lock()
    record.subscribers = []
    record.connected = False
    record.container = None
    record.container_starting = False
    record.busy = threading.Event()
    record.touch = lambda: None
    return record


def _assert_ws_denied(client, path, headers=None, why=""):
    """Connect expecting the handshake to be denied."""
    try:
        with client.websocket_connect(path, headers=headers or {}):
            pass
    except Exception:
        return
    raise AssertionError(why or "the WebSocket handshake must have been denied")


def test_load_remote_access_normalizes_origin_and_owner():
    remote = load_remote_access(
        {
            REMOTE_URL_ENV: "https://Laptop.Tailnet.ts.net/",
            REMOTE_OWNER_ENV: " Me@Example.com ",
        }
    )

    assert remote.origin == REMOTE_ORIGIN
    assert remote.owner == REMOTE_OWNER
    assert remote.is_remote_host(REMOTE_HOST)
    assert remote.is_remote_host(f"{REMOTE_HOST}:443")
    assert remote.is_owner("ME@example.com")
    assert not remote.is_owner("someone@example.com")


def test_load_remote_access_rejects_unsafe_values():
    bad_values = [
        {"SYNA_REMOTE_URL": "http://laptop.tailnet.ts.net"},
        {"SYNA_REMOTE_URL": "https://laptop.tailnet.ts.net/path"},
        {"SYNA_REMOTE_URL": "https://user@laptop.tailnet.ts.net"},
        {"SYNA_REMOTE_URL": "https://laptop.tailnet.ts.net?x=1"},
        {"SYNA_REMOTE_URL": "https://laptop.tailnet.ts.net"},
        {"SYNA_REMOTE_URL": "https://laptop.tailnet.ts.net:bad"},
    ]

    for env in bad_values:
        try:
            load_remote_access(env)
        except ValueError:
            continue
        raise AssertionError(f"unsafe remote configuration was accepted: {env}")


def test_remote_requests_require_the_configured_owner(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_access())
    client = TestClient(server.app)

    missing_identity = client.get("/", headers=_remote_headers())
    wrong_identity = client.get(
        "/",
        headers=_remote_headers(**{"Tailscale-User-Login": "someone@example.com"}),
    )
    allowed = client.get(
        "/",
        headers=_remote_headers(**{"Tailscale-User-Login": REMOTE_OWNER}),
    )

    assert missing_identity.status_code == 403
    assert wrong_identity.status_code == 403
    assert allowed.status_code == 200
    assert "secret123" in allowed.text


def test_remote_requests_still_need_the_session_token(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_access())
    client = TestClient(server.app)
    headers = _remote_headers(**{"Tailscale-User-Login": REMOTE_OWNER})

    denied = client.get("/api/files/unknown/unknown", headers=headers)
    allowed = client.get(
        "/api/files/unknown/unknown",
        headers={**headers, "X-Syna-Token": "secret123"},
    )

    assert denied.status_code == 401
    assert allowed.status_code == 404


def test_remote_trusted_proxy_accepts_remote_host_without_identity(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_proxy_access())
    client = TestClient(server.app)

    allowed = client.get("/", headers=_remote_headers())
    lookalike = client.get(
        "/",
        headers={"Host": f"{REMOTE_HOST}.evil.example", "X-Syna-Token": "secret123"},
    )

    assert allowed.status_code == 200
    assert "secret123" in allowed.text
    assert lookalike.status_code == 403


def test_remote_host_lookalike_is_rejected(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_access())
    client = TestClient(server.app)

    response = client.get(
        "/",
        headers={
            "Host": f"{REMOTE_HOST}.evil.example",
            "Tailscale-User-Login": REMOTE_OWNER,
            "X-Syna-Token": "secret123",
        },
    )

    assert response.status_code == 403


def test_local_requests_do_not_need_the_remote_identity(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_access())
    client = TestClient(server.app)

    response = client.get("/", headers=LOCAL_HOST)

    assert response.status_code == 200


def test_remote_websocket_requires_owner_and_pinned_origin(monkeypatch):
    monkeypatch.setattr(server, "AUTH_TOKEN", "secret123")
    monkeypatch.setattr(server, "REMOTE_ACCESS", _remote_access())
    record = _make_ws_record()
    monkeypatch.setattr(server, "get_or_create_session", lambda client_id: record)
    client = TestClient(server.app)
    path = "/ws/remote?token=secret123"

    _assert_ws_denied(
        client,
        path,
        headers=_remote_headers(
            Origin=REMOTE_ORIGIN,
            **{"Tailscale-User-Login": "someone@example.com"},
        ),
        why="a remote WebSocket must require the owner identity",
    )
    _assert_ws_denied(
        client,
        path,
        headers=_remote_headers(
            Origin="https://evil.example",
            **{"Tailscale-User-Login": REMOTE_OWNER},
        ),
        why="a remote WebSocket must require the pinned remote origin",
    )
    with client.websocket_connect(
        path,
        headers=_remote_headers(
            Origin=REMOTE_ORIGIN,
            **{"Tailscale-User-Login": REMOTE_OWNER},
        ),
    ) as websocket:
        assert websocket.receive_json() == {"type": "history_done"}


def main():
    """Run every remote access test and report a summary."""
    run_suite(
        [
            test_load_remote_access_normalizes_origin_and_owner,
            test_load_remote_access_rejects_unsafe_values,
            test_remote_requests_require_the_configured_owner,
            test_remote_requests_still_need_the_session_token,
            test_remote_trusted_proxy_accepts_remote_host_without_identity,
            test_remote_host_lookalike_is_rejected,
            test_local_requests_do_not_need_the_remote_identity,
            test_remote_websocket_requires_owner_and_pinned_origin,
        ]
    )


if __name__ == "__main__":
    main()
