"""Keeps requests to addresses chosen by strangers off the bridge's own
network.

A handle is a hostname and a DID document names any PDS it likes, so
without care either could point at the homeserver's admin API, a database
or a router. The client used for all of them checks where it connects:

- only public addresses a hostname resolves to are used, and it is refused
  if it has none (some real sites publish a stray private one too),
- the connection goes to an address that was checked, so DNS can't answer
  differently the second time (TLS still verifies the hostname).

A refused connection fails like an unreachable host.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx

logger = logging.getLogger(__name__)

# How long to wait for one address before also trying the next one.
_ATTEMPT_DELAY = 0.25
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public(address: str) -> bool:
    """Whether ``address`` is on the public internet. An IPv6 address that
    carries an IPv4 one is judged by that."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        else:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def resolve(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise httpcore.ConnectError(f"Could not resolve {host}") from exc
    return list(dict.fromkeys(info[4][0] for info in infos))


def _interleaved(addresses: list[str]) -> list[str]:
    """The resolver's order, but alternating families after the first, so
    one broken family doesn't hold up the other."""
    first = [a for a in addresses if (":" in a) == (":" in addresses[0])]
    other = [a for a in addresses if (":" in a) != (":" in addresses[0])]
    out: list[str] = []
    while first or other:
        out += first[:1] + other[:1]
        first, other = first[1:], other[1:]
    return out


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    """Opens connections to public addresses only."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                addresses = [a for a in await resolve(host, port) if is_public(a)]
                if not addresses:
                    logger.warning("Refused to connect to %s:%d, which has no public address", host, port)
                    raise httpcore.ConnectError(f"{host} has no public address")
                return await self._connect_first(
                    _interleaved(addresses), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(f"Timed out connecting to {host}") from exc

    async def _connect_first(self, addresses: list[str], port: int, **kwargs: Any) -> httpcore.AsyncNetworkStream:
        """The first of ``addresses`` to answer, each tried shortly after
        the one before it, or straight away once every earlier one failed."""
        waiting = list(addresses)
        running: set[asyncio.Task[httpcore.AsyncNetworkStream]] = set()
        winner: httpcore.AsyncNetworkStream | None = None
        error: Exception | None = None
        try:
            while waiting or running:
                if waiting:
                    running.add(asyncio.create_task(self._inner.connect_tcp(waiting.pop(0), port, **kwargs)))
                done, running = await asyncio.wait(
                    running, timeout=_ATTEMPT_DELAY if waiting else None, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if (failure := task.exception()) is not None:
                        error = failure if isinstance(failure, Exception) else error
                    elif winner is None:
                        winner = task.result()
                    else:
                        await task.result().aclose()
                if winner is not None:
                    return winner
            raise error or httpcore.ConnectError("Could not connect")
        finally:
            for task in running:
                task.add_done_callback(_close_unused)
                task.cancel()

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise httpcore.ConnectError("Unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def _close_unused(task: asyncio.Task[httpcore.AsyncNetworkStream]) -> None:
    if not task.cancelled() and task.exception() is None:
        asyncio.ensure_future(task.result().aclose())


def public_client() -> httpx.AsyncClient:
    """The client for addresses chosen by strangers (``fetch_public``).

    A proxy from the environment (``HTTPS_PROXY`` and so on) is still used,
    and then it is the proxy that has to check where it connects."""
    client = httpx.AsyncClient(timeout=15.0)
    # httpx has no public way to set this, and giving it a transport of our
    # own would make it ignore the environment's proxies.
    pool = client._transport._pool
    if not hasattr(pool, "_network_backend"):
        raise RuntimeError("This version of httpx can't be kept off private addresses")
    pool._network_backend = PublicOnlyBackend()
    return client
