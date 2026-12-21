"""Configure Tailscale Serve as the secure phone-facing entry point for Syna.

The script verifies the local Tailscale connection, points the persistent
Tailscale Serve HTTPS listener at the loopback Syna server, and writes the
remote URL and owner login into the Syna data home `.env`. Run it after
signing in to Tailscale on this machine.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from syna.config import load_config
from syna.remote_access import REMOTE_OWNER_ENV, REMOTE_URL_ENV
from syna.setup import write_env_file

TAILSCALE_CANDIDATES = (
    Path(r"C:\Program Files\Tailscale\tailscale.exe"),
    Path(r"C:\Program Files (x86)\Tailscale\tailscale.exe"),
)
TAILSCALE_INSTALL_HINT = (
    "Install Tailscale first (winget install --id Tailscale.Tailscale -e),"
    " sign in, then run this script again."
)


def find_tailscale() -> str:
    """Return the Tailscale CLI path or exit with an install hint."""
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in TAILSCALE_CANDIDATES:
        if candidate.is_file():
            return str(candidate)
    raise SystemExit(TAILSCALE_INSTALL_HINT)


def run_tailscale(
    tailscale: str, *arguments: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run one Tailscale CLI command and surface its stderr on failure."""
    try:
        result = subprocess.run(
            [tailscale, *arguments],
            capture_output=True,
            check=False,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(f"Could not run tailscale: {exc}") from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise SystemExit(
            f"`tailscale {' '.join(arguments)}` failed: {detail or 'unknown error'}"
        )
    return result


def resolve_tailscale_identity(status: dict[str, Any]) -> tuple[str, str]:
    """Return the MagicDNS hostname and login of this tailnet device's owner."""
    if status.get("BackendState") != "Running":
        state = status.get("BackendState") or "not connected"
        message = f"Tailscale is {state}. Run `tailscale up` and sign in, then retry."
        auth_url = status.get("AuthURL")
        if auth_url:
            message += f" Login URL: {auth_url}"
        raise SystemExit(message)

    self_node = status.get("Self") or {}
    hostname = str(self_node.get("DNSName") or "").strip().rstrip(".").lower()
    if not hostname:
        raise SystemExit(
            "Could not read this device's MagicDNS name. Enable MagicDNS and"
            " HTTPS certificates in the Tailscale admin console, then retry."
        )

    user_id = str(self_node.get("UserID") or "")
    users = status.get("User") or {}
    profile = users.get(user_id) if isinstance(users, dict) else None
    owner = ""
    if isinstance(profile, dict):
        owner = str(profile.get("LoginName") or "").strip()
    if not owner:
        raise SystemExit(
            "Could not read the Tailscale owner login from `tailscale status`."
        )
    return hostname, owner


def allow_funnel_enabled(serve_status: dict[str, Any]) -> bool:
    """Whether the persistent Serve configuration exposes any public Funnel."""
    allow_funnel = serve_status.get("AllowFunnel")
    return isinstance(allow_funnel, dict) and any(
        bool(value) for value in allow_funnel.values()
    )


def is_loopback_binding(host: str) -> bool:
    """Whether server_host points at a loopback interface."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def configure_serve(tailscale: str, port: int) -> None:
    """Point Tailscale Serve's HTTPS port 443 at the loopback Syna server."""
    run_tailscale(tailscale, "serve", "--bg", "--https=443", f"http://127.0.0.1:{port}")
    status_result = run_tailscale(tailscale, "serve", "status", "--json", check=False)
    if status_result.returncode != 0:
        return
    try:
        serve_status = json.loads(status_result.stdout or "{}")
    except json.JSONDecodeError:
        return
    if allow_funnel_enabled(serve_status):
        raise SystemExit(
            "Tailscale Funnel is enabled for a Serve port. Run"
            " `tailscale funnel reset` and run this script again; Funnel"
            " exposes the server to the public internet."
        )


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Expose the loopback Syna server over tailnet-only HTTPS with"
            " Tailscale Serve and lock it to your Tailscale identity."
        )
    )
    return parser.parse_args()


def main() -> None:
    """Set up Tailscale Serve and record the remote access settings."""
    parse_args()
    runtime_config = load_config()
    server_host = str(runtime_config.get("server_host", "127.0.0.1"))
    if not is_loopback_binding(server_host):
        raise SystemExit(
            f"server_host is {server_host!r}. Set it to 127.0.0.1 in config.json"
            " so only Tailscale Serve can reach Syna."
        )
    port = int(runtime_config.get("server_port", 8000))

    tailscale = find_tailscale()
    status_result = run_tailscale(tailscale, "status", "--json")
    try:
        status = json.loads(status_result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Could not parse `tailscale status`: {exc}") from exc
    hostname, owner = resolve_tailscale_identity(status)
    origin = f"https://{hostname}"

    configure_serve(tailscale, port)
    env_path = write_env_file(
        {
            REMOTE_URL_ENV: origin,
            REMOTE_OWNER_ENV: owner,
        }
    )

    print(f"Remote access configured in {env_path}")
    print(f"  URL: {origin}")
    print(f"  Owner: {owner}")
    print("Start Syna with `uv run syna` (or `uv run syna-server`), then open")
    print(f"  {origin}")
    print("on your phone while Tailscale is connected.")


if __name__ == "__main__":
    main()
