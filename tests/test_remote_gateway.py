"""Unit tests for the local Tailscale source-IP TLS gateway."""

import ipaddress
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from _runner import run_suite

from syna.remote_gateway import (
    ALLOWED_IPS_ENV,
    PROXY_V2_SIGNATURE,
    TLS_CERT_ENV,
    TLS_KEY_ENV,
    ProxyProtocolError,
    load_remote_gateway_config,
    read_proxy_header,
)


class FakeSocket:
    """Minimal recv-only socket for header parser tests."""

    def __init__(self, data: bytes):
        self._data = bytearray(data)

    def recv(self, count: int) -> bytes:
        if not self._data:
            return b""
        result = bytes(self._data[:count])
        del self._data[:count]
        return result


def _proxy_v2_header(source: str, destination: str, family: str = "ipv4") -> bytes:
    """Build a minimal PROXY protocol v2 TCP header."""
    src = ipaddress.ip_address(source)
    dst = ipaddress.ip_address(destination)
    if family == "ipv4":
        family_byte = 0x11
        address_bytes = src.packed + dst.packed
    else:
        family_byte = 0x21
        address_bytes = src.packed + dst.packed
    payload = address_bytes + (12345).to_bytes(2, "big") + (443).to_bytes(2, "big")
    return (
        PROXY_V2_SIGNATURE
        + b"\x21"
        + bytes([family_byte])
        + len(payload).to_bytes(2, "big")
        + payload
    )


def test_read_proxy_header_parses_ipv4_source():
    source = read_proxy_header(
        FakeSocket(_proxy_v2_header("100.120.135.8", "100.91.185.53"))
    )

    assert str(source) == "100.120.135.8"


def test_read_proxy_header_parses_ipv6_and_mapped_ipv4():
    ipv6_source = read_proxy_header(
        FakeSocket(
            _proxy_v2_header(
                "fd7a:115c:a1e0::1",
                "fd7a:115c:a1e0::2",
                family="ipv6",
            )
        )
    )
    mapped_source = read_proxy_header(
        FakeSocket(
            _proxy_v2_header(
                "::ffff:100.120.135.8",
                "::ffff:100.91.185.53",
                family="ipv6",
            )
        )
    )

    assert str(ipv6_source) == "fd7a:115c:a1e0::1"
    assert str(mapped_source) == "100.120.135.8"


def test_read_proxy_header_rejects_missing_signature():
    try:
        read_proxy_header(FakeSocket(b"GET / HTTP/1.1\r\n"))
    except ProxyProtocolError:
        return
    raise AssertionError("a plain HTTP request must not pass the proxy parser")


def test_gateway_config_requires_explicit_allowed_ip():
    with tempfile.TemporaryDirectory(prefix="syna-gateway-test-") as directory:
        cert = Path(directory) / "server.crt"
        key = Path(directory) / "server.key"
        cert.write_text("cert")
        key.write_text("key")

        try:
            load_remote_gateway_config(
                {
                    TLS_CERT_ENV: str(cert),
                    TLS_KEY_ENV: str(key),
                    ALLOWED_IPS_ENV: "",
                },
                8000,
            )
        except ValueError:
            pass
        else:
            raise AssertionError("a gateway without allowed IPs must be rejected")

        config = load_remote_gateway_config(
            {
                TLS_CERT_ENV: str(cert),
                TLS_KEY_ENV: str(key),
                ALLOWED_IPS_ENV: "100.120.135.8, fd7a:115c:a1e0::1",
            },
            8000,
        )
        assert config is not None
        assert str(ipaddress.ip_address("100.120.135.8")) in {
            str(ip) for ip in config.allowed_ips
        }
        assert config.upstream_port == 8000


def main():
    """Run every remote gateway test and report a summary."""
    run_suite(
        [
            test_read_proxy_header_parses_ipv4_source,
            test_read_proxy_header_parses_ipv6_and_mapped_ipv4,
            test_read_proxy_header_rejects_missing_signature,
            test_gateway_config_requires_explicit_allowed_ip,
        ]
    )


if __name__ == "__main__":
    main()
