"""Users of other homeservers in the widget: whose word is taken, and what
their sessions are good for."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from bridge import widget_outsiders as wo
from tests.test_widget_api import env  # noqa: F401


def request(path="/widget/api/session", on=True):
    return SimpleNamespace(url=SimpleNamespace(path=path), state=SimpleNamespace(), app=APP(on))


class APP:
    def __init__(self, on):
        self.state = SimpleNamespace(config=SimpleNamespace(bridge=SimpleNamespace(widget_other_homeservers=on)))


def serve(monkeypatch, answers):
    """Stands in for the network: {(host, port, path): (status, location, body)}."""
    asked = []

    async def get(host, port, target, host_header):
        asked.append((host, port, target.split("?")[0], host_header))
        answer = answers.get((host, port, target.split("?")[0]))
        return None if answer is None else (answer[0], answer[1], json.dumps(answer[2]).encode())

    monkeypatch.setattr(wo, "_get", get)
    return asked


INFO = "/_matrix/federation/v1/openid/userinfo"
KNOWN = "/.well-known/matrix/server"


def verify(server="them.example", token="t", req=None):
    return asyncio.run(wo.verify(req or request(), server, token))


def refused(*args, **kwargs):
    with pytest.raises(HTTPException) as caught:
        verify(*args, **kwargs)
    return caught.value.status_code


def test_discovery(monkeypatch):
    sub = {"sub": "@u:them.example"}
    asked = serve(monkeypatch, {("them.example", 8448, INFO): (200, "", sub)})
    assert verify() == "@u:them.example" and asked[-1] == ("them.example", 8448, INFO, "them.example")
    asked = serve(monkeypatch, {("them.example", 443, KNOWN): (200, "", {"m.server": "hs.other.example:443"}),
                                ("hs.other.example", 443, INFO): (200, "", sub)})
    assert verify() == "@u:them.example" and asked[-1] == ("hs.other.example", 443, INFO, "hs.other.example:443")
    serve(monkeypatch, {("them.example", 443, KNOWN): (302, "https://www.them.example/m", {}),
                        ("www.them.example", 443, "/m"): (200, "", {"m.server": "hs.them.example"}),
                        ("hs.them.example", 8448, INFO): (200, "", sub)})
    assert verify() == "@u:them.example"
    asked = serve(monkeypatch, {("them.example", 8000, INFO): (200, "", {"sub": "@u:them.example:8000"})})
    assert verify("them.example:8000") == "@u:them.example:8000" and len(asked) == 1


@pytest.mark.parametrize("sub", [
    "@admin:example.org", "@u:them.example.evil.example", "@u:Them.example", "u:them.example", "@:them.example",
    "@u", "", None, 5, ["@u:them.example"], "@u\n:them.example", "@u:them.example:8448", "@" + "u" * 300 + ":them.example",
])
def test_a_homeserver_speaks_only_for_its_own_users(monkeypatch, sub):
    serve(monkeypatch, {("them.example", 8448, INFO): (200, "", {"sub": sub})})
    assert refused() == 403


@pytest.mark.parametrize("server", [
    "", "localhost", "127.0.0.1", "10.0.0.1:8448", "[::1]", "them.example/x", "them.example@evil.example", "them.example:0",
    "them.example:99999", "them.example?x", "a b.example", "THEM.example", "them..example", "-a.example", None, 5, "a." * 200 + "example",
    "0x7f.1", "them.example\n",
])
def test_names_that_are_not_homeservers_are_never_asked(monkeypatch, server):
    asked = serve(monkeypatch, {})
    assert refused(server) == 403 and not asked


def test_bad_tokens_and_answers(monkeypatch):
    serve(monkeypatch, {("them.example", 8448, INFO): (401, "", {"sub": "@u:them.example"})})
    assert refused() == 403 and refused(token="") == 403 and refused(token=None) == 403 and refused(token="x" * 2000) == 403
    asked = serve(monkeypatch, {("them.example", 443, KNOWN): (302, "http://127.0.0.1/", {})})
    refused()
    assert all(host == "them.example" for host, *_ in asked)


def test_only_public_addresses(monkeypatch):
    async def infos(self, host, port, **_):
        return [(0, 0, 0, "", (a, port)) for a in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "::ffff:10.0.0.1", "64:ff9b::a00:1")]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", infos)
    assert asyncio.run(wo._addresses("them.example", 8448)) == []


def test_sign_ins_are_limited_per_homeserver(monkeypatch):
    serve(monkeypatch, {})
    req = request()
    assert [refused(req=req) for _ in range(wo._SIGN_INS_PER_SERVER + 1)][-1] == 429
    assert refused("another.example", req=req) == 403


def test_what_an_outsider_may_ask_for():
    req = request("/widget/api/context")
    wo.check(req, "@u:them.example")
    wo.check(request("/widget/api/my_avatar"), "@u:them.example")  # their own picture, for the profile preview
    wo.check(request("/widget/api/prefs"), "@u:them.example")  # their own browse list
    for path in ("/widget/api/browse/timeline", "/widget/api/follow", "/widget/api/known/posts"):
        with pytest.raises(HTTPException):
            wo.check(request(path), "@u:them.example")
    with pytest.raises(HTTPException):
        wo.check(request("/widget/api/context", on=False), "@u:them.example")


# -- every route there is ------------------------------------------------------------------------


def sweep(client, session, app, prefixes):
    """{(method, path): status} of every route, as this session."""
    import re

    out = {}

    def walk(routes):
        for route in routes:
            path, methods = getattr(route, "path", ""), getattr(route, "methods", None) or ()
            for sub in (getattr(route, "routes", None), getattr(getattr(route, "original_router", None), "routes", None)):
                if sub:
                    walk(sub)
            if not path.startswith(prefixes):
                continue
            for method in set(methods) - {"HEAD", "OPTIONS"}:
                # Whatever its parameters are called, so that none is refused for lacking one.
                query = {p: "x" for p in ("room_id", "domain", "actor_id", "uri", "actor", "q", "feed", "ref", "pubkey", "game", "kind",
                                           "which", "did", "state", "url", "key", "host", "name")}
                query["room_id"] = ""
                made = client.request(method, re.sub(r"{[^}]*}", "x", path), params=query, follow_redirects=False,
                                      headers={"Authorization": f"Bearer {session}"}, **({"json": {"room_id": ""}} if method == "POST" else {}))
                out[(method, path)] = made.status_code
    walk(app.routes)
    return out


def test_outsiders_get_nothing_else(env, monkeypatch):
    from dataclasses import replace

    from bridge import widget

    app = env.client.app
    config = app.state.config
    monkeypatch.setattr(app.state, "config", replace(config, bridge=replace(config.bridge, widget_other_homeservers=True)))
    monkeypatch.setattr(wo, "_REQUESTS_PER_SERVER", 10_000)
    session = widget._new_session("@u:them.example", outsider=True)
    found = sweep(env.client, session, app, ("/widget/api/",))
    assert len(found) > 30
    allowed = {path for (_, path), status in found.items() if status not in (403, 404, 405)}
    anyone = {path for (_, path), status in sweep(env.client, "nothing", app, ("/widget/api/",)).items() if status != 401}
    # Signing in to their own Bluesky account (the page's OAuth) too.
    assert allowed - anyone == {"/widget/api/context", "/widget/api/prefs", "/widget/api/direct_login/start"}, sorted(allowed - anyone)
    context = env.client.get("/widget/api/context", params={"room_id": ""}, headers={"Authorization": f"Bearer {session}"}).json()
    assert context["profile"]["access"] == "none" and context["is_admin"] is False


def test_sign_in_is_off_unless_turned_on(env, monkeypatch):
    from dataclasses import replace

    serve(monkeypatch, {("them.example", 8448, INFO): (200, "", {"sub": "@u:them.example"})})
    sign_in = lambda: env.client.post("/widget/api/session", json={"access_token": "t", "matrix_server_name": "them.example"})
    assert sign_in().status_code == 403
    app, config = env.client.app, env.client.app.state.config
    monkeypatch.setattr(app.state, "config", replace(config, bridge=replace(config.bridge, widget_other_homeservers=True)))
    answer = sign_in().json()
    assert answer["matrix_user_id"] == "@u:them.example" and answer["outsider"] is True
    # What a bundled copy of the page checks it can still speak.
    assert answer["api"] >= answer["api_min"] >= 1
