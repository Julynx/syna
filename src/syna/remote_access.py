"""Remote access settings for serving the web UI through Tailscale Serve.

Tailscale Serve terminates HTTPS on the tailnet and forwards requests to the
loopback-bound Syna server. The settings in this module tell the server which
public origin to trust and which Tailscale identity is allowed to use it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

REMOTE_URL_ENV = "SYNA_REMOTE_URL"
REMOTE_OWNER_ENV = "SYNA_REMOTE_OWNER"


@dataclass(frozen=True)
class RemoteAccess:
    """Validated remote access settings for one Tailscale Serve origin."""

    origin: str
    hostname: str
    host_headers: frozenset[str]
    owner: str

    def is_remote_host(self, host_header: str) -> bool:
        """Whether an HTTP Host header names the configured remote origin."""
        return host_header.strip().lower() in self.host_headers

    def is_owner(self, login_header: str) -> bool:
        """Whether a Tailscale login header names the allowed owner."""
        return login_header.strip().lower() == self.owner


def load_remote_access(env: Mapping[str, str]) -> RemoteAccess | None:
    """Parse and validate the remote access settings from environment data.

    Both settings must be present together. The URL must be a bare HTTPS
    origin because it is matched exactly against Host and Origin headers. An
    error is raised instead of silently accepting a misconfigured value so a
    server started for remote access cannot fail open.
    """
    raw_url = (env.get(REMOTE_URL_ENV) or "").strip()
    if not raw_url:
        return None
    owner = (env.get(REMOTE_OWNER_ENV) or "").strip().lower()
    if not owner:
        raise ValueError(
            f"{REMOTE_OWNER_ENV} must be set when {REMOTE_URL_ENV} is set."
        )
    parts = urlsplit(raw_url)
    if parts.scheme.lower() != "https":
        raise ValueError(f"{REMOTE_URL_ENV} must use https://.")
    if parts.username or parts.password:
        raise ValueError(f"{REMOTE_URL_ENV} must not include credentials.")
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise ValueError(f"{REMOTE_URL_ENV} must be a bare origin without a path.")
    hostname = (parts.hostname or "").rstrip(".").lower()
    if not hostname:
        raise ValueError(f"{REMOTE_URL_ENV} must include a hostname.")
    if ":" in hostname:
        raise ValueError(f"{REMOTE_URL_ENV} must use a hostname, not an IPv6 address.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"{REMOTE_URL_ENV} has an invalid port.") from exc
    if port is not None and port != 443:
        netloc = f"{hostname}:{port}"
        host_headers = frozenset({netloc})
    else:
        netloc = hostname
        host_headers = frozenset({hostname, f"{hostname}:443"})
    return RemoteAccess(
        origin=f"https://{netloc}",
        hostname=hostname,
        host_headers=host_headers,
        owner=owner,
    )
