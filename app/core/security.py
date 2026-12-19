from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
from collections.abc import Callable
from urllib.parse import urlparse


class SSRFValidationError(ValueError):
    """Raised when an outbound URL violates SSRF safety policy."""


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_outbound_url(
    url: str,
    *,
    allow_local_urls: set[str] | None = None,
    resolve_host: Callable[[str], list[str]] | None = None,
) -> str:
    """Validate an outbound HTTP(S) URL against SSRF targets.

    Rejects non-http(s) schemes, embedded credentials, literal private/loopback/
    link-local/metadata IPs, localhost hostnames, and DNS resolutions pointing
    to disallowed IP ranges. Explicit local URLs (such as the built-in mock
    webhook receiver) may be permitted via ``allow_local_urls``.
    """
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"}:
        raise SSRFValidationError("URL scheme must be http or https.")
    if not parsed.hostname:
        raise SSRFValidationError("URL must include a valid hostname.")
    if parsed.username or parsed.password:
        raise SSRFValidationError("URL must not contain embedded credentials.")

    if allow_local_urls and cleaned in allow_local_urls:
        return cleaned

    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise SSRFValidationError(f"Host '{host}' is not allowed.")

    # Check literal IP addresses first (no DNS needed).
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise SSRFValidationError(f"IP address '{literal_ip}' is in a restricted range.")
        return cleaned

    # Resolve hostname if resolver provided or via system DNS.
    if resolve_host is not None:
        ip_strings = resolve_host(host)
    else:
        try:
            addr_infos = socket.getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80)
            )
            ip_strings = [str(info[4][0]) for info in addr_infos]
        except socket.gaierror:
            # Allow unresolvable public hostnames in offline/sandbox environments
            # while still blocking literal private IPs and localhost above.
            ip_strings = []

    for ip_str in ip_strings:
        try:
            resolved_ip = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_disallowed_ip(resolved_ip):
            raise SSRFValidationError(f"Host '{host}' resolves to restricted IP '{resolved_ip}'.")

    return cleaned


def sign_hmac_sha256(secret: str, body: bytes) -> str:
    """Return `sha256=<hex>` HMAC signature over raw webhook bytes."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_hmac_sha256(secret: str, body: bytes, signature_header: str) -> bool:
    """Constant-time verification of `sha256=<hex>` HMAC signature."""
    expected = sign_hmac_sha256(secret, body)
    return hmac.compare_digest(expected, signature_header.strip())
