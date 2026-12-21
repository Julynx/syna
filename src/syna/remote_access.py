"""Remote access settings for serving the web UI outside localhost.

Two authentication paths are supported for the remote origin. A Tailscale
Serve reverse proxy injects the authenticated owner's login header. The
local remote gateway terminates TLS itself, verifies the client's Tailscale
source address, and marks itself as trusted with SYNA_REMOTE_TRUSTED_PROXY.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

REMOTE_URL_ENV = "SYNA_REMOTE_URL"
REMOTE_OWNER_ENV = "SYNA_REMOTE_OWNER"
REMOTE_TRUSTED_PROXY_ENV = "SYNA_REMOTE_TRUSTED_PROXY"

TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True)
class RemoteAccess:
    """Validated remote access settings for one trusted origin."""

    origin: str
    hostname: str
    host_headers: frozenset[str]
    owner: str | None
    trusted_proxy: bool

    def is_remote_host(self, host_header: str) -> bool:
        """Whether an HTTP Host header names the configured remote origin."""
        return host_header.strip().lower() in self.host_headers

    def is_owner(self, login_header: str) -> bool:
        """Whether a Tailscale login header names the allowed owner."""
        return self.owner is not None and login_header.strip().lower() == self.owner

    def requires_identity(self) -> bool:
        """Whether requests need a Tailscale Serve identity header."""
        return self.owner is not None and not self.trusted_proxy


def load_remote_access(env: Mapping[str, str]) -> RemoteAccess | None:
    """Parse and validate the remote access settings from environment data.

    The URL must be a bare HTTPS origin because it is matched exactly
    against Host and Origin headers. Either an owner login or the trusted
    local proxy flag is required. An error is raised instead of silently
    accepting a misconfigured value so a server started for remote access
    cannot fail open.
    """
    raw_url = (env.get(REMOTE_URL_ENV) or "").strip()
    if not raw_url:
        return None
    owner = (env.get(REMOTE_OWNER_ENV) or "").strip().lower() or None
    trusted_proxy = (
        env.get(REMOTE_TRUSTED_PROXY_ENV) or ""
    ).strip().lower() in TRUTHY_VALUES
    if owner is None and not trusted_proxy:
        raise ValueError(
            f"{REMOTE_OWNER_ENV} is required unless"
            f" {REMOTE_TRUSTED_PROXY_ENV} is enabled."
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
        trusted_proxy=trusted_proxy,
    )
