"""Local TLS gateway for Tailscale-only phone access.

Tailscale Serve forwards raw TCP from the tailnet to this localhost listener
and prepends a PROXY protocol v2 header with the original Tailscale source
address. The gateway accepts only explicitly allowed source addresses, keeps
the Tailscale-only path separate from the loopback-bound Syna server, then
terminates HTTPS and relays traffic to the server. No MagicDNS or phone DNS
configuration is required.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import ssl
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_PROXY_PORT = 8443
DEFAULT_PROXY_HOST = "127.0.0.1"
TLS_CERT_ENV = "SYNA_REMOTE_TLS_CERT"
TLS_KEY_ENV = "SYNA_REMOTE_TLS_KEY"
ALLOWED_IPS_ENV = "SYNA_REMOTE_ALLOWED_IPS"
PROXY_PORT_ENV = "SYNA_REMOTE_PROXY_PORT"

PROXY_V2_SIGNATURE = b"\r\n\r\n\x00\r\nQUIT\n"
IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class ProxyProtocolError(ConnectionError):
    """Raised when the local listener receives an invalid PROXY header."""


@dataclass(frozen=True)
class RemoteGatewayConfig:
    """Validated settings for the local TLS gateway."""

    certfile: Path
    keyfile: Path
    allowed_ips: frozenset[IPAddress]
    listen_host: str
    listen_port: int
    upstream_host: str
    upstream_port: int


def _parse_allowed_ips(raw_ips: str) -> frozenset[IPAddress]:
    """Parse the comma-separated Tailscale source-address allowlist."""
    allowed: set[IPAddress] = set()
    for raw_ip in raw_ips.split(","):
        value = raw_ip.strip()
        if not value:
            continue
        try:
            allowed.add(ipaddress.ip_address(value))
        except ValueError as exc:
            raise ValueError(f"Invalid remote gateway allowed IP: {value!r}") from exc
    if not allowed:
        raise ValueError(f"{ALLOWED_IPS_ENV} must list at least one IP address.")
    return frozenset(allowed)


def load_remote_gateway_config(
    env: Mapping[str, str], upstream_port: int
) -> RemoteGatewayConfig | None:
    """Build gateway settings from environment values, or None when disabled."""
    raw_cert = (env.get(TLS_CERT_ENV) or "").strip()
    raw_key = (env.get(TLS_KEY_ENV) or "").strip()
    if not raw_cert and not raw_key:
        return None
    if not raw_cert or not raw_key:
        raise ValueError(f"Both {TLS_CERT_ENV} and {TLS_KEY_ENV} must be set together.")
    certfile = Path(raw_cert).expanduser()
    keyfile = Path(raw_key).expanduser()
    if not certfile.is_file():
        raise ValueError(f"Remote gateway certificate not found: {certfile}")
    if not keyfile.is_file():
        raise ValueError(f"Remote gateway key not found: {keyfile}")
    allowed_ips = _parse_allowed_ips(env.get(ALLOWED_IPS_ENV) or "")
    raw_port = (env.get(PROXY_PORT_ENV) or "").strip()
    try:
        listen_port = int(raw_port) if raw_port else DEFAULT_PROXY_PORT
    except ValueError as exc:
        raise ValueError(f"{PROXY_PORT_ENV} must be a port number.") from exc
    if not 1 <= listen_port <= 65535:
        raise ValueError(f"{PROXY_PORT_ENV} must be between 1 and 65535.")
    return RemoteGatewayConfig(
        certfile=certfile,
        keyfile=keyfile,
        allowed_ips=allowed_ips,
        listen_host=DEFAULT_PROXY_HOST,
        listen_port=listen_port,
        upstream_host=DEFAULT_PROXY_HOST,
        upstream_port=upstream_port,
    )


def _recv_exact(conn: socket.socket, count: int) -> bytes:
    """Read exactly count bytes or raise ConnectionError on EOF."""
    chunks = bytearray()
    while len(chunks) < count:
        chunk = conn.recv(count - len(chunks))
        if not chunk:
            raise ConnectionError("unexpected end of PROXY header")
        chunks.extend(chunk)
    return bytes(chunks)


def _normalize_ip(ip: IPAddress) -> IPAddress:
    """Unwrap an IPv4-mapped IPv6 source address to plain IPv4."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def read_proxy_header(conn: socket.socket) -> IPAddress:
    """Read a PROXY protocol v2 header and return the client source address."""
    if _recv_exact(conn, len(PROXY_V2_SIGNATURE)) != PROXY_V2_SIGNATURE:
        raise ProxyProtocolError("missing PROXY protocol v2 signature")
    version_and_family = _recv_exact(conn, 4)
    version_command = version_and_family[0]
    family_protocol = version_and_family[1]
    length = int.from_bytes(version_and_family[2:4], "big")
    if version_command != 0x21:
        raise ProxyProtocolError("expected PROXY v2 command header")
    if length > 65535:
        raise ProxyProtocolError("PROXY header too large")
    payload = _recv_exact(conn, length)
    if family_protocol == 0x11:
        if len(payload) < 12:
            raise ProxyProtocolError("truncated IPv4 PROXY header")
        return _normalize_ip(ipaddress.IPv4Address(payload[:4]))
    if family_protocol == 0x21:
        if len(payload) < 36:
            raise ProxyProtocolError("truncated IPv6 PROXY header")
        return _normalize_ip(ipaddress.IPv6Address(payload[:16]))
    raise ProxyProtocolError("unsupported PROXY address family")


def _relay_sockets(left: socket.socket, right: socket.socket) -> None:
    """Copy bytes in both directions until either side closes."""

    def pipe(source: socket.socket, destination: socket.socket) -> None:
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                destination.sendall(data)
        except OSError:
            pass
        finally:
            try:
                destination.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    upstream_reader = threading.Thread(
        target=pipe, args=(right, left), daemon=True, name="syna-gateway-reader"
    )
    upstream_reader.start()
    pipe(left, right)
    upstream_reader.join()


class RemoteGateway:
    """Threaded localhost TLS gateway used behind Tailscale Serve TCP."""

    def __init__(self, config: RemoteGatewayConfig):
        self.config = config
        self._ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ssl_context.load_cert_chain(str(config.certfile), str(config.keyfile))
        self._stop_event = threading.Event()
        self._listener: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None

    def start(self) -> None:
        """Bind the loopback listener and start accepting connections."""
        if self._listener is not None:
            return
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.config.listen_host, self.config.listen_port))
            listener.listen(16)
            listener.settimeout(0.5)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self._accept_thread = threading.Thread(
            target=self._accept_loop,
            name="syna-remote-gateway",
            daemon=True,
        )
        self._accept_thread.start()

    def stop(self) -> None:
        """Stop accepting new connections and close the listener."""
        self._stop_event.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2)

    def _accept_loop(self) -> None:
        """Accept local gateway connections until stopped."""
        listener = self._listener
        if listener is None:
            return
        while not self._stop_event.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_client,
                args=(client,),
                daemon=True,
                name="syna-gateway-client",
            ).start()

    def _handle_client(self, client: socket.socket) -> None:
        """Validate the proxy source, terminate TLS, and relay to Syna."""
        tls_client: ssl.SSLSocket | None = None
        try:
            client.settimeout(10)
            source_ip = read_proxy_header(client)
            if source_ip not in self.config.allowed_ips:
                logger.warning("Rejected gateway client from %s.", source_ip)
                return
            client.settimeout(30)
            tls_client = self._ssl_context.wrap_socket(client, server_side=True)
            tls_client.settimeout(None)
            with socket.create_connection(
                (self.config.upstream_host, self.config.upstream_port), timeout=10
            ) as upstream:
                upstream.settimeout(None)
                _relay_sockets(tls_client, upstream)
        except (OSError, ssl.SSLError) as exc:
            logger.debug("Remote gateway connection ended: %s", exc)
        finally:
            if tls_client is not None:
                try:
                    tls_client.close()
                except OSError:
                    pass
            try:
                client.close()
            except OSError:
                pass


def start_remote_gateway(
    env: Mapping[str, str], upstream_port: int
) -> RemoteGateway | None:
    """Start the configured gateway, returning None when it is disabled."""
    config = load_remote_gateway_config(env, upstream_port)
    if config is None:
        return None
    gateway = RemoteGateway(config)
    gateway.start()
    logger.info(
        "Remote HTTPS gateway listening on %s:%s for %s.",
        config.listen_host,
        config.listen_port,
        ", ".join(sorted(str(ip) for ip in config.allowed_ips)),
    )
    return gateway
