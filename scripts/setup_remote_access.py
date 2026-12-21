"""Configure Tailscale-only HTTPS access for the Syna web UI.

The phone connects over Tailscale to the laptop's Tailscale IP. No MagicDNS
or phone DNS change is needed. Tailscale Serve forwards raw TCP from the
tailnet to the local TLS gateway, which verifies the phone's Tailscale source
address and requires the certificate issued for the laptop's Tailscale IP.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from syna.config import get_data_home, load_config
from syna.remote_access import (
    REMOTE_OWNER_ENV,
    REMOTE_TRUSTED_PROXY_ENV,
    REMOTE_URL_ENV,
)
from syna.remote_gateway import (
    ALLOWED_IPS_ENV,
    DEFAULT_PROXY_PORT,
    PROXY_PORT_ENV,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
)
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


def _ipv4_for_peer(peer: dict[str, Any]) -> ipaddress.IPv4Address | None:
    """Return the first IPv4 address from a Tailscale peer record."""
    for raw_ip in peer.get("TailscaleIPs") or []:
        try:
            address = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if isinstance(address, ipaddress.IPv4Address):
            return address
    return None


def _peer_label(peer: dict[str, Any]) -> str:
    """Return a human-readable label for a Tailscale peer."""
    return str(peer.get("HostName") or peer.get("DNSName") or "unknown")


def resolve_tailscale_addresses(
    status: dict[str, Any], phone_name: str | None = None
) -> tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]:
    """Return this machine's IPv4 and the allowed phone's IPv4."""
    if status.get("BackendState") != "Running":
        message = (
            f"Tailscale is {status.get('BackendState') or 'not connected'}."
            " Run `tailscale up` and sign in, then retry."
        )
        raise SystemExit(message)
    self_node = status.get("Self") or {}
    self_ip = _ipv4_for_peer(self_node)
    if self_ip is None:
        raise SystemExit("Could not read this laptop's Tailscale IPv4 address.")

    peers = [
        peer for peer in (status.get("Peer") or {}).values() if isinstance(peer, dict)
    ]
    if phone_name:
        wanted = phone_name.strip().lower().rstrip(".")
        matches = [
            peer
            for peer in peers
            if wanted
            in {
                str(peer.get("HostName") or "").lower(),
                str(peer.get("DNSName") or "").lower().rstrip("."),
            }
        ]
    else:
        mobile = [
            peer
            for peer in peers
            if str(peer.get("OS") or "").lower() in {"android", "ios"}
        ]
        if len(mobile) == 1:
            matches = mobile
        elif len(peers) == 1:
            matches = peers
        else:
            raise SystemExit(
                "Could not identify one phone in Tailscale. Pass --phone with"
                " the phone's Tailscale device name."
            )
    if len(matches) != 1:
        raise SystemExit(
            "Expected exactly one matching Tailscale phone peer; found"
            f" {len(matches)}. Pass --phone with the device name."
        )
    phone_peer = matches[0]
    phone_ip = _ipv4_for_peer(phone_peer)
    if phone_ip is None:
        raise SystemExit(
            f"Tailscale peer {_peer_label(phone_peer)!r} has no IPv4 address."
        )
    return self_ip, phone_ip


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


def configure_serve(tailscale: str, proxy_port: int) -> None:
    """Expose the local gateway on Tailscale port 443 with PROXY protocol."""
    run_tailscale(
        tailscale,
        "serve",
        "--bg",
        "--tcp=443",
        "--proxy-protocol=2",
        f"tcp://127.0.0.1:{proxy_port}",
    )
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


def _write_private_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    """Write an unencrypted PEM private key readable only by the owner."""
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _new_rsa_key() -> rsa.RSAPrivateKey:
    """Generate the key size used for the local CA and server certificate."""
    return rsa.generate_private_key(public_exponent=65537, key_size=3072)


def _build_ca_certificate(key: rsa.RSAPrivateKey) -> x509.Certificate:
    """Create the self-signed local CA installed once on the phone."""
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Syna Remote CA")])
    public_key = key.public_key()
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
        .sign(key, hashes.SHA256())
    )


def _build_server_certificate(
    key: rsa.RSAPrivateKey,
    ca_cert: x509.Certificate,
    ca_key: rsa.RSAPrivateKey,
    ip_address: ipaddress.IPv4Address,
    hostname: str,
) -> x509.Certificate:
    """Issue the server certificate for the laptop's Tailscale IP."""
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"Syna {ip_address}")])
    public_key = key.public_key()
    san = [x509.IPAddress(ip_address)]
    if hostname:
        san.append(x509.DNSName(hostname))
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=730))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )


def ensure_certificates(
    cert_dir: Path, ip_address: ipaddress.IPv4Address, hostname: str
) -> tuple[Path, Path, Path]:
    """Ensure a CA and a server certificate covering this Tailscale IP exist."""
    cert_dir.mkdir(parents=True, exist_ok=True)
    ca_cert_path = cert_dir / "ca.crt"
    ca_key_path = cert_dir / "ca.key"
    server_cert_path = cert_dir / "server.crt"
    server_key_path = cert_dir / "server.key"

    if not ca_cert_path.is_file() or not ca_key_path.is_file():
        ca_key = _new_rsa_key()
        ca_cert = _build_ca_certificate(ca_key)
        _write_private_key(ca_key_path, ca_key)
        ca_cert_path.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    else:
        ca_key = serialization.load_pem_private_key(
            ca_key_path.read_bytes(), password=None
        )
        ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())

    need_server_cert = True
    if server_cert_path.is_file() and server_key_path.is_file():
        try:
            existing = x509.load_pem_x509_certificate(server_cert_path.read_bytes())
            san = existing.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            valid_until = existing.not_valid_after_utc
            if x509.IPAddress(ip_address) in san and valid_until > datetime.now(
                UTC
            ) + timedelta(days=30):
                need_server_cert = False
        except (ValueError, x509.ExtensionNotFound):
            need_server_cert = True
    if need_server_cert:
        server_key = _new_rsa_key()
        server_cert = _build_server_certificate(
            server_key, ca_cert, ca_key, ip_address, hostname
        )
        _write_private_key(server_key_path, server_key)
        server_cert_path.write_bytes(
            server_cert.public_bytes(serialization.Encoding.PEM)
        )
    return ca_cert_path, server_cert_path, server_key_path


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Expose the loopback Syna server over Tailscale-only HTTPS, bound"
            " to your phone's Tailscale source address."
        )
    )
    parser.add_argument(
        "--phone",
        help="Tailscale device name of the phone to allow (optional if unique).",
    )
    return parser.parse_args()


def main() -> None:
    """Generate certificates, configure Tailscale Serve, and record settings."""
    arguments = parse_args()
    runtime_config = load_config()
    server_host = str(runtime_config.get("server_host", "127.0.0.1"))
    if not is_loopback_binding(server_host):
        raise SystemExit(
            f"server_host is {server_host!r}. Set it to 127.0.0.1 in config.json"
            " so only the local gateway can reach Syna."
        )
    proxy_port = DEFAULT_PROXY_PORT
    tailscale = find_tailscale()
    status_result = run_tailscale(tailscale, "status", "--json")
    try:
        status = json.loads(status_result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Could not parse `tailscale status`: {exc}") from exc
    self_ip, phone_ip = resolve_tailscale_addresses(status, arguments.phone)
    hostname = str((status.get("Self") or {}).get("DNSName") or "").rstrip(".").lower()
    cert_dir = get_data_home() / "remote-access"
    ca_cert_path, server_cert_path, server_key_path = ensure_certificates(
        cert_dir, self_ip, hostname
    )

    configure_serve(tailscale, proxy_port)
    env_path = write_env_file(
        {
            REMOTE_URL_ENV: f"https://{self_ip}",
            REMOTE_OWNER_ENV: "",
            REMOTE_TRUSTED_PROXY_ENV: "1",
            TLS_CERT_ENV: server_cert_path.as_posix(),
            TLS_KEY_ENV: server_key_path.as_posix(),
            ALLOWED_IPS_ENV: str(phone_ip),
            PROXY_PORT_ENV: str(proxy_port),
        }
    )

    print(f"Remote access configured in {env_path}")
    print(f"  Phone URL: https://{self_ip}/")
    print(f"  Allowed phone Tailscale IP: {phone_ip}")
    print(f"  Phone CA certificate: {ca_cert_path}")
    print()
    print("One-time phone steps:")
    print("  1. Open Tailscale, tap your profile icon, open DNS settings, and")
    print("     turn OFF 'Use Tailscale DNS'. Keep the Tailscale VPN connected.")
    print("  2. Transfer and install the CA certificate above on the phone.")
    print("  3. Open the phone URL and bookmark it.")
    print("  4. Start Syna with `uv run syna` on the laptop.")


if __name__ == "__main__":
    main()
