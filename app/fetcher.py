"""Fetch user-supplied URLs without letting them reach the private network.

Users choose the URL and the server makes the request, which is the classic
setup for server-side request forgery (SSRF). The host is resolved once, every
address must be public, and the connection goes to that exact address. Resolving
again at connect time would let a hostile DNS server swap in 127.0.0.1.
"""

import asyncio
import ipaddress
import json
import random
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.config import settings

DEMO_URL = "demo://orders"
DEMO_RELEASES = (
    "v1: original",
    "v2: adds a field",
    "v3: nullable and reformatted fields",
    "v4: rename and type change",
)


class FetchError(Exception):
    def __init__(self, message: str, status_code: int | None = None, latency_ms: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.latency_ms = latency_ms


@dataclass
class Fetched:
    payload: Any
    status_code: int
    latency_ms: int


def validate_url(url: str) -> str:
    url = url.strip()
    if url == DEMO_URL:
        return url
    try:
        parsed = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        raise ValueError("This is not a valid URL") from None
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ValueError("Enter a full http:// or https:// URL")
    if parsed.userinfo or urlsplit(url).username is not None:
        raise ValueError("Remove the username and password from the URL")
    return url


def is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast


async def resolve_public(host: str, port: int) -> str:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise FetchError("Could not find this host") from None
    addresses = [entry[4][0] for entry in found]
    if not addresses or not all(is_public(address) for address in addresses):
        raise FetchError("This host is on a private network, so it cannot be monitored")
    # Prefer IPv4: many container hosts have no outbound IPv6.
    return min(addresses, key=lambda address: ":" in address)


async def _get(url: str) -> tuple[int, bytes]:
    target = httpx.URL(url)
    port = target.port or (443 if target.scheme == "https" else 80)
    address = await resolve_public(target.host, port)
    async with (
        # trust_env=False: a proxy from the environment would undo the pinning.
        httpx.AsyncClient(timeout=settings.fetch_timeout_seconds, follow_redirects=False, trust_env=False) as client,
        client.stream(
            "GET",
            target.copy_with(host=address),
            headers={
                "Host": target.netloc.decode("ascii"),
                "Accept": "application/json",
                "User-Agent": "ContractPulse/1.0",
            },
            # TLS still names and verifies the original host, not the address.
            extensions={"sni_hostname": target.raw_host.decode("ascii")},
        ) as response,
    ):
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body += chunk
            if len(body) > settings.max_response_bytes:
                raise FetchError("The response is too large", response.status_code)
        return response.status_code, bytes(body)


async def fetch(url: str, demo_stage: int = 0) -> Fetched:
    if url == DEMO_URL:
        return Fetched(demo_payload(demo_stage), 200, random.randint(40, 95))

    started = time.perf_counter()

    def elapsed() -> int:
        return round((time.perf_counter() - started) * 1000)

    try:
        async with asyncio.timeout(settings.fetch_timeout_seconds):
            status, body = await _get(url)
    except FetchError as error:
        error.latency_ms = elapsed()
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise FetchError("The API did not answer in time", latency_ms=elapsed()) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise FetchError("Could not connect to this API", latency_ms=elapsed()) from None

    latency = elapsed()
    if 300 <= status < 400:
        raise FetchError("This URL redirects. Use the final address instead.", status, latency)
    if not 200 <= status < 300:
        raise FetchError(f"The API answered with HTTP {status}", status, latency)
    try:
        return Fetched(json.loads(body), status, latency)
    except (ValueError, RecursionError):
        raise FetchError("The response is not valid JSON", status, latency) from None


def demo_payload(stage: int) -> dict[str, Any]:
    """A pretend orders API whose later releases change its responses."""

    def order(number: int) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": number,
            "status": random.choice(["paid", "shipped", "pending"]),
            "total": round(random.uniform(10, 400), 2) + 0.001,
            "created_at": f"2026-01-{number % 28 + 1:02}T09:30:00Z",
            "customer": {"id": number * 7, "email": f"buyer{number}@example.com", "phone": "555-0100"},
            "lines": [{"sku": f"SKU-{number}", "quantity": random.randint(1, 5)}],
        }
        if number % 2:
            data["coupon"] = "WELCOME10"
        if stage >= 1:
            data["currency"] = "USD"
        if stage >= 2:
            data["customer"]["phone"] = None if number % 2 else "555-0100"
            data["created_at"] = f"{number % 28 + 1:02}/01/2026 09:30"
        if stage >= 3:
            data["customer"]["email_address"] = data["customer"].pop("email")
            data["id"] = f"ord_{number}"
        return data

    return {"page": 1, "orders": [order(n) for n in range(101, 105)]}
