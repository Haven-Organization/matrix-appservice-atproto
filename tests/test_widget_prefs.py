"""What the widget keeps on the bridge for each user (bridge.widget_prefs):
their added feeds, wherever they open the page."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import bridge.widget as widget
from bridge import widget_outsiders as wo
from bridge import widget_prefs
from tests.test_widget_api import STRANGER, USER, auth, env  # noqa: F401

FEEDS = [{"uri": "at://did:plc:cccccccccccccccccccccccc/app.bsky.feed.generator/cats", "display_name": "Cats", "avatar_url": None}]


def get(env, headers):
    return env.client.get("/widget/api/prefs", headers=headers)


def put(env, headers, name, value):
    return env.client.put("/widget/api/prefs", json={"name": name, "value": value}, headers=headers)


def test_empty_then_kept_then_dropped(env):
    headers = auth()
    assert get(env, headers).json() == {"prefs": {}}
    assert put(env, headers, "feeds", FEEDS).json() == {"ok": True}
    assert get(env, headers).json() == {"prefs": {"feeds": FEEDS}}
    assert put(env, headers, "feeds", []).status_code == 200
    assert get(env, headers).json() == {"prefs": {"feeds": []}}  # an emptied list is kept as such
    assert put(env, headers, "feeds", None).status_code == 200
    assert get(env, headers).json() == {"prefs": {}}
    assert asyncio.run(env.repository.get_value(f"widget_prefs:{USER}")) is None


def test_only_known_names_and_well_formed_requests(env):
    headers = auth()
    assert put(env, headers, "relays", ["x"]).status_code == 400
    for body in ({"name": "feeds"}, {"value": []}, {"name": 5, "value": []}, ["feeds", []]):
        assert env.client.put("/widget/api/prefs", json=body, headers=headers).status_code == 400
    assert env.client.put("/widget/api/prefs", content=b"{nope", headers=headers).status_code == 400
    assert env.client.put("/widget/api/prefs", content=b'{"name": "feeds", "value": NaN}', headers=headers).status_code == 400
    assert get(env, headers).json() == {"prefs": {}}


def test_size_is_capped(env):
    headers = auth()
    big = [{"uri": "at://x/" + "a" * 100}] * (widget_prefs.MAX_BYTES // 100)
    assert put(env, headers, "feeds", big).status_code == 413
    assert put(env, headers, "feeds", "a" * (widget_prefs.MAX_BYTES - 100)).status_code == 200
    huge = b'{"name": "feeds", "value": "' + b"a" * (widget_prefs.MAX_BYTES * 2) + b'"}'
    assert env.client.put("/widget/api/prefs", content=huge, headers=headers).status_code == 413


def test_needs_a_session(env):
    assert env.client.get("/widget/api/prefs").status_code == 401
    assert env.client.put("/widget/api/prefs", json={"name": "feeds", "value": FEEDS}).status_code == 401
    assert get(env, {"Authorization": "Bearer nothing"}).status_code == 401


def test_each_user_their_own(env):
    put(env, auth(USER), "feeds", FEEDS)
    assert get(env, auth(STRANGER)).json() == {"prefs": {}}
    put(env, auth(STRANGER), "feeds", [])
    assert get(env, auth(USER)).json() == {"prefs": {"feeds": FEEDS}}


def test_outsiders_too(env, monkeypatch):
    app = env.client.app
    config = app.state.config
    monkeypatch.setattr(app.state, "config", replace(config, bridge=replace(config.bridge, widget_other_homeservers=True)))
    monkeypatch.setattr(wo, "_PREFS_PER_SERVER", 4)
    headers = {"Authorization": "Bearer " + widget._new_session("@u:them.example", outsider=True)}
    assert put(env, headers, "feeds", FEEDS).status_code == 200
    assert get(env, headers).json() == {"prefs": {"feeds": FEEDS}}
    assert get(env, auth()).json() == {"prefs": {}}
    # As often as their homeserver's share allows.
    assert [get(env, headers).status_code for _ in range(4)][-1] == 429
