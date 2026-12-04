"""bridge.additional_domains: what the config may say, and what an
additional domain's address serves."""

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient

from bridge import additional_domains as ad

PRIMARY = {"primary_domain": "example.org", "primary_base_url": "https://bridge.example.org"}


def parse(raw):
    return ad.parse(raw, **PRIMARY)


def test_nothing_configured():
    assert parse(None) == () and parse([]) == ()


def test_an_entry():
    (one,) = parse([{"domain": "Example.COM.", "public_base_url": "https://bridge.example.com/"}])
    assert one == ad.AdditionalDomain("example.com", "https://bridge.example.com", "example.com")
    assert one.host == "bridge.example.com"
    (two,) = parse([{"domain": "example.com", "public_base_url": "https://example.com", "matrix_server_name": "matrix.example.com"}])
    assert two.matrix_server_name == "matrix.example.com"


@pytest.mark.parametrize("raw", [
    "example.com", {"domain": "example.com"}, ["example.com"],
    [{"public_base_url": "https://bridge.example.com"}],
    [{"domain": "not a domain", "public_base_url": "https://bridge.example.com"}],
    [{"domain": "example.com"}],
    [{"domain": "example.com", "public_base_url": "http://bridge.example.com"}],
    [{"domain": "example.com", "public_base_url": "https://bridge.example.com/sub"}],
    [{"domain": "example.org", "public_base_url": "https://bridge.example.com"}],
    [{"domain": "example.com", "public_base_url": "https://bridge.example.org"}],
    [{"domain": "example.com", "public_base_url": "https://a.example.com"},
     {"domain": "example.com", "public_base_url": "https://b.example.com"}],
    [{"domain": "example.com", "public_base_url": "https://a.example.com"},
     {"domain": "example.net", "public_base_url": "https://a.example.com"}],
    [{"domain": "example.com", "public_base_url": "https://a.example.com", "matrix_server_name": "m.example"},
     {"domain": "example.net", "public_base_url": "https://b.example.com", "matrix_server_name": "m.example"}],
])
def test_mistakes_are_refused(raw):
    with pytest.raises(ValueError):
        parse(raw)


def client(domains):
    async def ok(request):
        return PlainTextResponse("ok")

    async def socket(ws):
        await ws.accept()
        await ws.send_text("ok")
        await ws.close()

    app = Starlette(routes=[
        Route("/widget", ok), Route("/widget/api/context", ok), Route("/actor/alice", ok), Route("/", ok),
        WebSocketRoute("/", socket),
    ])
    app.state.config = SimpleNamespace(bridge=SimpleNamespace(additional_domains=domains))
    app.add_middleware(ad.AdditionalDomainHosts)
    return TestClient(app)


DOMAINS = parse([{"domain": "example.com", "public_base_url": "https://bridge.example.com"}])


@pytest.mark.parametrize("host", ["bridge.example.com", "BRIDGE.example.com:443"])
def test_an_additional_address_serves_only_the_widget(host):
    c = client(DOMAINS)
    for path in ("/widget", "/widget/api/context"):
        assert c.get(path, headers={"host": host}).text == "ok"
    for path in ("/actor/alice", "/", "/widgetx"):
        assert c.get(path, headers={"host": host}).status_code == 404
    with pytest.raises(Exception):
        with c.websocket_connect("/", headers={"host": host}) as ws:
            ws.receive_text()


def test_everything_else_is_as_before():
    for c, host in ((client(DOMAINS), "bridge.example.org"), (client(()), "bridge.example.com")):
        assert c.get("/actor/alice", headers={"host": host}).text == "ok"
        with c.websocket_connect("/", headers={"host": host}) as ws:
            assert ws.receive_text() == "ok"


def test_a_bridge_can_open_more_paths():
    c = client(DOMAINS)
    c.app.state.additional_domain_paths = lambda path: path in ("/", "/widget")
    host = {"host": "bridge.example.com"}
    assert c.get("/", headers=host).text == "ok" and c.get("/actor/alice", headers=host).status_code == 404
    with c.websocket_connect("/", headers=host) as ws:
        assert ws.receive_text() == "ok"
