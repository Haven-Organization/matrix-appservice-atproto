"""Addresses chosen by strangers never reach the bridge's own network
(bridge.safe_network, bridge.atproto.identity.fetch_public).

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio

import httpcore
import httpx
import pytest

from bridge import safe_network
from bridge.atproto import identity


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "240.0.0.1",
    "::1", "::", "fe80::1", "fe80::1%eth0", "fd00::1", "ff02::1", "::ffff:192.168.1.1", "::127.0.0.1",
    "2002:c0a8:0101::1", "64:ff9b::c0a8:101", "nonsense",
])
def test_not_public(address) -> None:
    assert not safe_network.is_public(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "2606:4700:4700::1111", "64:ff9b::808:808", "::ffff:8.8.8.8"])
def test_public(address) -> None:
    assert safe_network.is_public(address)


class Network(httpcore.AsyncNetworkBackend):
    """Records the addresses connected to."""

    def __init__(self, behaviour=None) -> None:
        self.connected: list[str] = []
        self.behaviour = behaviour or {}

    async def connect_tcp(self, host, port, **kwargs):
        self.connected.append(host)
        behaviour = self.behaviour.get(host, 0)
        if behaviour == "fail":
            raise httpcore.ConnectError("refused")
        await asyncio.sleep(behaviour)
        return host


def _answer(monkeypatch, *answers):
    queue = list(answers)

    async def resolve(host, port):
        return queue.pop(0)

    monkeypatch.setattr(safe_network, "resolve", resolve)


def _connect(network, **kwargs):
    return asyncio.run(safe_network.PublicOnlyBackend(inner=network).connect_tcp("site.example", 443, **kwargs))


def test_only_the_public_addresses_are_used(monkeypatch) -> None:
    _answer(monkeypatch, ["127.0.0.1", "fe80::1", "8.8.8.8"])
    network = Network()
    assert _connect(network) == "8.8.8.8" and network.connected == ["8.8.8.8"]


def test_no_public_address_is_refused(monkeypatch) -> None:
    _answer(monkeypatch, ["127.0.0.1", "10.0.0.1"])
    network = Network()
    with pytest.raises(httpcore.ConnectError):
        _connect(network)
    assert network.connected == []


@pytest.mark.parametrize("first", [30, "fail"])
def test_the_next_address_is_tried(monkeypatch, first) -> None:
    _answer(monkeypatch, ["2606:4700:4700::1111", "1.1.1.1"])
    assert _connect(Network({"2606:4700:4700::1111": first}), timeout=5) == "1.1.1.1"


def test_connecting_times_out(monkeypatch) -> None:
    _answer(monkeypatch, ["1.1.1.1"])
    with pytest.raises(httpcore.ConnectTimeout):
        _connect(Network({"1.1.1.1": 30}), timeout=0.2)


def _with_server(use):
    """``use(port, hits)`` with a local HTTP server; returns what reached it."""
    async def scenario():
        hits: list[bytes] = []

        async def answer(reader, writer):
            hits.append(await reader.readline())
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(answer, "127.0.0.1", 0)
        try:
            await use(server.sockets[0].getsockname()[1])
        finally:
            server.close()
        return hits

    return asyncio.run(scenario())


def test_the_client_refuses_local_addresses() -> None:
    async def use(port):
        async with safe_network.public_client() as client:
            for host in ("127.0.0.1", "localhost", "2130706433", "0x7f.1", "[::ffff:127.0.0.1]", "0"):
                with pytest.raises(httpx.ConnectError):
                    await client.get(f"http://{host}:{port}/")

    assert _with_server(use) == []


def test_dns_changing_its_answer_is_no_way_in(monkeypatch) -> None:
    """fetch_public's own check passes; the connection's answer is local."""
    async def public(host, port):
        return ["8.8.8.8"]

    async def local(host, port):
        return ["127.0.0.1"]

    monkeypatch.setattr(identity, "resolve", public)
    monkeypatch.setattr(safe_network, "resolve", local)

    async def use(port):
        async with safe_network.public_client() as client:
            assert await identity.fetch_public(client, f"https://rebind.example:{port}/") is None

    assert _with_server(use) == []


def test_bare_addresses_are_never_fetched() -> None:
    assert asyncio.run(identity.fetch_public(None, "https://8.8.8.8/")) is None
