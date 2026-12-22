"""The widget's JSON API (bridge.widget, bridge.widget_browse) against a
stand-in homeserver and AppView: no network.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bridge.widget as widget
import bridge.widget_browse as browse
import bridge.widget_page as widget_page
from bridge.atproto.handles import HandlePolicy
from bridge.atproto.identity import Fetched
from bridge.bridge_settings import KEY_PREFIX
from bridge.config import load_config
from bridge.domains import HandleDomains
from bridge.post_lookup import PostRef
from bridge.repository import Account, MirroredPost, RemoteAccount
from bridge.sqlite_repository import SqliteBridgeRepository
from tests.test_bridge_settings import BASE_YAML

USER = "@alice:example.org"
ADMIN = "@admin:example.org"
STRANGER = "@bob:example.org"
WIDGET_ROOM = "!widget:example.org"
PROFILE_ROOM = "!profile:example.org"
OWN_DID = "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa"
REMOTE_DID = "did:plc:bbbbbbbbbbbbbbbbbbbbbbbb"
REMOTE_ROOM = "!remote:example.org"
FEED_URI = "at://did:plc:cccccccccccccccccccccccc/app.bsky.feed.generator/cats"
POST_URI = f"at://{REMOTE_DID}/app.bsky.feed.post/3kpost"
REPLY_URI = f"at://{REMOTE_DID}/app.bsky.feed.post/3kreply"


class FakeSynapse:
    def __init__(self) -> None:
        self.state: dict[tuple[str, str, str], dict] = {}
        self.members: dict[str, set[str]] = {WIDGET_ROOM: {USER, ADMIN, STRANGER}, PROFILE_ROOM: {USER}}
        self.invites: list[tuple[str, str]] = []
        self.state_writes: list[tuple[str, str, dict]] = []
        self.account_data: dict[tuple[str, str], dict] = {}
        self.created = 0

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        if event_type == "m.room.member":
            return {"membership": "join"} if state_key in self.members.get(room_id, set()) else None
        return self.state.get((room_id, event_type, state_key))

    async def get_joined_members(self, room_id, *, as_user_id):
        return sorted(self.members.get(room_id, set()))

    async def invite_user(self, room_id, user_id, *, as_user_id, is_direct=False):
        self.invites.append((room_id, user_id))

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        self.state[(room_id, event_type, state_key)] = content
        self.state_writes.append((room_id, event_type, content))
        return "$state"

    async def upload_media(self, data, content_type, filename, *, as_user_id):
        return "mxc://example.org/uploaded"

    async def get_account_data(self, user_id, event_type):
        return self.account_data.get((user_id, event_type))

    async def set_account_data(self, user_id, event_type, content):
        self.account_data[(user_id, event_type)] = content

    async def create_room(self, **kwargs):
        self.created += 1
        return "!backstage:example.org"

    async def is_server_admin(self, user_id):
        return False

    async def get_profile(self, user_id):
        return {}


def _author(did, handle, name):
    return {"did": did, "handle": handle, "displayName": name, "avatar": f"https://cdn.example.org/{handle}.jpg"}


def _post_view(uri, text, *, reply_to=None):
    record = {"$type": "app.bsky.feed.post", "text": text, "createdAt": "2026-11-27T10:00:00Z"}
    if reply_to:
        record["reply"] = {"parent": {"uri": reply_to, "cid": "x"}, "root": {"uri": reply_to, "cid": "x"}}
    return {
        "uri": uri, "cid": "bafycid", "author": _author(REMOTE_DID, "carol.example.org", "Carol"), "record": record,
        "embed": {"$type": "app.bsky.embed.images#view", "images": [{"thumb": "https://cdn.example.org/t.jpg", "fullsize": "https://cdn.example.org/f.jpg", "alt": "a cat"}]},
        "replyCount": 2, "repostCount": 3, "quoteCount": 1, "likeCount": 9,
    }


PUBLIC = {
    "app.bsky.feed.getFeed": lambda p: {"feed": [{"post": _post_view(POST_URI, "hello <b>world</b>"), "reason": {"$type": "app.bsky.feed.defs#reasonRepost", "by": _author("did:plc:dddddddddddddddddddddddd", "dave.example.org", "Dave")}}], "cursor": "next"} if p.get("feed") != FEED_URI else None,
    "app.bsky.feed.getSuggestedFeeds": lambda p: {"feeds": [{"uri": FEED_URI, "displayName": "Cats", "creator": _author("did:plc:cccccccccccccccccccccccc", "cats.example.org", "Cats")}]},
    "app.bsky.unspecced.getPopularFeedGenerators": lambda p: {"feeds": []},
    "app.bsky.feed.getFeedGenerator": lambda p: {"view": {"uri": p["feed"], "displayName": "Cats", "avatar": "https://cdn.example.org/cats.jpg", "creator": _author("did:plc:cccccccccccccccccccccccc", "cats.example.org", "Cats")}, "isOnline": True} if p["feed"] == FEED_URI else None,
    "app.bsky.actor.searchActors": lambda p: {"actors": [_author(REMOTE_DID, "carol.example.org", "Carol")]},
    "app.bsky.feed.getPostThread": lambda p: {"thread": {
        "$type": "app.bsky.feed.defs#threadViewPost", "post": _post_view(REPLY_URI, "a reply", reply_to=POST_URI),
        "parent": {"$type": "app.bsky.feed.defs#threadViewPost", "post": _post_view(POST_URI, "root")},
        "replies": [{"$type": "app.bsky.feed.defs#threadViewPost", "post": _post_view(f"at://{REMOTE_DID}/app.bsky.feed.post/3kchild", "child"), "replies": []},
                    {"$type": "app.bsky.feed.defs#notFoundPost"}],
    }} if p["uri"] in (REPLY_URI, POST_URI) else None,
    "app.bsky.actor.getProfile": lambda p: {**_author(REMOTE_DID, "carol.example.org", "Carol"), "description": "see https://example.org\nbye", "followersCount": 5, "followsCount": 6, "postsCount": 7} if p["actor"] in (REMOTE_DID, "carol.example.org") else None,
    "app.bsky.feed.getAuthorFeed": lambda p: {"feed": [{"post": _post_view(POST_URI, "mine")}]},
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = load_config(_write(tmp_path, BASE_YAML.replace("  admin_token: operator-secret", f"  admins: ['{ADMIN}']")))
    repository = SqliteBridgeRepository(":memory:")
    synapse = FakeSynapse()
    calls = SimpleNamespace(public=[], authed=[], synced=[], imported=[])

    async def fake_fetch_public(http_client, url, *, params=None, max_bytes=0):
        method = url.rsplit("/", 1)[-1]
        calls.public.append((method, dict(params or {})))
        answer = PUBLIC.get(method, lambda p: None)(params or {})
        return None if answer is None else Fetched(json.dumps(answer).encode(), "application/json")

    async def fake_authed_get(request, account, method, params):
        calls.authed.append((account.did, method, dict(params)))
        if method == "app.bsky.feed.searchPosts":
            return {"posts": [_post_view(POST_URI, "found")], "cursor": None}
        return {"feed": [{"post": _post_view(POST_URI, "followed")}], "cursor": None}

    async def fake_resolve_handle(http_client, handle):
        return {"cats.example.org": "did:plc:cccccccccccccccccccccccc", "carol.example.org": REMOTE_DID}.get(handle)

    async def fake_sync(app, account):
        calls.synced.append(account.did)

    async def fake_import_post(app, uri, **kwargs):
        calls.imported.append(uri)
        return PostRef(uri, "cid", REMOTE_ROOM, "$imported", "@at_x:example.org", uri, "cid")

    async def fake_noop(*args, **kwargs):
        return None

    async def no_block(request, account, did):
        return None

    monkeypatch.setattr(browse, "fetch_public", fake_fetch_public)
    monkeypatch.setattr(browse, "authed_get", fake_authed_get)
    monkeypatch.setattr(browse, "resolve_handle", fake_resolve_handle)
    monkeypatch.setattr(browse, "_block_rkey", no_block)
    monkeypatch.setattr(widget, "sync_profile_record", fake_sync)
    monkeypatch.setattr(widget, "import_post", fake_import_post)
    monkeypatch.setattr(widget, "invite_to_room", fake_noop)
    monkeypatch.setattr(widget, "add_room_to_space", fake_noop)
    browse._suggested_cache.update(at=0.0, feeds=[])

    app = FastAPI()
    app.include_router(widget.router)
    app.include_router(browse.router)
    policy = HandleDomains(HandlePolicy("example.org", reserved=[], allowed=[], infrastructure=set()), server_name="example.org")
    app.state.base_config = config
    app.state.config = config
    app.state.repository = repository
    app.state.synapse = synapse
    app.state.handle_policy = policy
    app.state.handle_prober = None
    app.state.http_client = app.state.service_client = None
    app.state.background_tasks = set()
    app.state.pds = SimpleNamespace(handle_of=lambda account: policy.handle_for_label(account.label),
                                    update_settings=lambda **kwargs: None)
    client = TestClient(app)
    return SimpleNamespace(app=app, client=client, synapse=synapse, repository=repository, calls=calls, config=config)


def _write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return path


def auth(user=USER):
    return {"Authorization": f"Bearer {widget._new_session(user)}"}


def add_account(env, *, profile_room=True):
    account = Account(
        did=OWN_DID, matrix_user_id=USER, label="alice", signing_key_hex="00" * 32, genesis_operation="{}",
        plc_registered=True, active=True, rev="", commit_cid="", commit_block=b"", data_cid="", created_at="2026-11-27",
    )
    async def seed():
        await env.repository.create_account(account)
        if profile_room:
            await env.repository.set_profile_room(OWN_DID, PROFILE_ROOM)

    _run(env, seed())
    return account


def _run(env, coroutine):
    return asyncio.run(coroutine)


# -- the page ------------------------------------------------------------------------------


def _page_text(client):
    """The page with its styles and script."""
    files = [client.get(f"/widget/page/{name}").text for name in (widget._PAGE.css, widget._PAGE.js)]
    return "".join([client.get("/widget").text, *files])


def test_page_is_served_uncached(env):
    response = env.client.get("/widget")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, must-revalidate"
    for marker in ('id="shell"', 'id="sidebar"', "Receive Invite", "Receive an invite to the backstage space?", "#1083fe",
                   "bluesky-bridge-browse-feeds", "bluesky-bridge-browse-feed\""):
        assert marker in _page_text(env.client)


def test_api_needs_a_session(env):
    assert env.client.get("/widget/api/browse/feeds").status_code == 401
    assert env.client.get("/widget/api/admin/settings").status_code == 401


def test_video_player_is_served(env):
    page = _page_text(env.client)
    # Beside the page in a bundled copy, from the bridge otherwise.
    assert f'(BUNDLED ? "" : "/widget/") + "hls.js?v={widget_page.HLS_VERSION}"' in page and "/*HLS_VERSION*/" not in page
    response = env.client.get("/widget/hls.js")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert f'"{widget_page.HLS_VERSION}"' in response.text
    assert response.headers["content-encoding"] == "gzip"
    plain = env.client.get("/widget/hls.js", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.content == response.content


# -- Home --------------------------------------------------------------------------------------


def test_video_embed_is_playable():
    stream = "https://video.example.org/playlist.m3u8"
    embed = {"$type": "app.bsky.embed.video#view", "playlist": stream, "thumbnail": "https://video.example.org/t.jpg",
             "aspectRatio": {"width": 924, "height": 610}, "alt": "a game"}
    expected = {"type": "video", "url": stream, "full_url": "https://post", "description": "a game",
                "poster": "https://video.example.org/t.jpg", "aspect": "924 / 610"}
    assert browse._media(embed, "https://post")[0] == [expected]
    with_media = {"$type": "app.bsky.embed.recordWithMedia#view", "media": embed, "record": {}}
    assert browse._media(with_media, "https://post")[0] == [expected]
    bare = browse._media({"$type": "app.bsky.embed.video#view", "playlist": stream, "aspectRatio": {"width": "1;x"}}, "u")[0]
    assert bare[0]["poster"] is None and bare[0]["aspect"] is None
    assert browse._media({"$type": "app.bsky.embed.video#view", "playlist": "javascript:x"}, "u")[0] == []


def test_feeds_lists_builtins_and_suggested(env):
    data = env.client.get("/widget/api/browse/feeds", headers=auth()).json()
    assert [(f["id"], f["available"]) for f in data["builtin"]] == [("following", False), ("discover", True)]
    assert data["suggested"][0]["uri"] == FEED_URI and data["suggested"][0]["creator_handle"] == "cats.example.org"


@pytest.mark.parametrize("reference", [
    "https://bsky.app/profile/cats.example.org/feed/cats",
    "https://bsky.app/profile/did:plc:cccccccccccccccccccccccc/feed/cats?ref=x",
    FEED_URI,
])
def test_feed_info_resolves_links(env, reference):
    response = env.client.get("/widget/api/browse/feed_info", params={"feed": reference}, headers=auth())
    assert response.status_code == 200
    data = response.json()
    assert data["uri"] == FEED_URI and data["display_name"] == "Cats" and data["avatar_url"]


def test_feed_info_rejects_other_links(env):
    for reference, status in (
        ("https://bsky.app/profile/cats.example.org/post/abc", 400),
        ("https://example.org/feed/cats", 400),
        ("https://bsky.app/profile/nobody.example.org/feed/cats", 400),  # handle doesn't resolve
        ("at://did:plc:cccccccccccccccccccccccc/app.bsky.feed.generator/dogs", 404),
    ):
        assert env.client.get("/widget/api/browse/feed_info", params={"feed": reference}, headers=auth()).status_code == status


def test_discover_timeline_marks_imported_posts(env):
    async def seed():
        await env.repository.add_mirrored_post(MirroredPost(POST_URI, REMOTE_ROOM, ["$event"], "bafycid"))

    _run(env, seed())
    data = env.client.get("/widget/api/browse/timeline", params={"feed": "discover"}, headers=auth()).json()
    assert data["cursor"] == "next"
    post = data["posts"][0]
    assert post["content_html"] == "hello &lt;b&gt;world&lt;/b&gt;"
    assert post["reposted_by"]["handle"] == "dave.example.org"
    assert post["already_imported"] and post["matrix_room_id"] == REMOTE_ROOM and post["matrix_event_id"] == "$event"
    assert post["counts"] == {"replies": 2, "reposts": 4, "likes": 9}
    assert post["media"][0]["full_url"] == "https://cdn.example.org/f.jpg"
    assert post["url"] == f"https://bsky.app/profile/{REMOTE_DID}/post/3kpost"
    assert env.calls.public[-1][1]["feed"] == browse.DISCOVER_FEED


def test_following_needs_an_identity_then_signs(env):
    data = env.client.get("/widget/api/browse/timeline", params={"feed": "following"}, headers=auth()).json()
    assert data["needs_profile"] is True and data["posts"] == []
    add_account(env)
    data = env.client.get("/widget/api/browse/timeline", params={"feed": "following"}, headers=auth()).json()
    assert data["posts"][0]["content_html"] == "followed"
    assert env.calls.authed[-1][:2] == (OWN_DID, "app.bsky.feed.getTimeline")


def test_custom_feed_falls_back_to_signed_request(env):
    # The public AppView refuses this feed; without an identity that is an error.
    assert env.client.get("/widget/api/browse/timeline", params={"feed": FEED_URI}, headers=auth()).status_code == 502
    add_account(env)
    response = env.client.get("/widget/api/browse/timeline", params={"feed": FEED_URI}, headers=auth())
    assert response.status_code == 200
    assert env.calls.authed[-1][1] == "app.bsky.feed.getFeed" and env.calls.authed[-1][2]["feed"] == FEED_URI
    assert env.client.get("/widget/api/browse/timeline", params={"feed": "nonsense"}, headers=auth()).status_code == 400


def test_search_accounts_and_posts(env):
    data = env.client.get("/widget/api/browse/search", params={"q": "carol"}, headers=auth()).json()
    assert data["accounts"][0]["handle"] == "carol.example.org"
    assert data["posts"] == [] and data["posts_need_profile"] is True
    add_account(env)
    data = env.client.get("/widget/api/browse/search", params={"q": "carol"}, headers=auth()).json()
    assert data["posts"][0]["content_html"] == "found" and data["posts_need_profile"] is False


def test_thread(env):
    response = env.client.get(
        "/widget/api/browse/thread", params={"uri": "https://bsky.app/profile/carol.example.org/post/3kreply"}, headers=auth()
    )
    data = response.json()
    assert data["post"]["uri"] == REPLY_URI and data["post"]["in_reply_to"] == POST_URI
    assert [p["uri"] for p in data["ancestors"]] == [POST_URI]
    assert len(data["replies"]) == 1 and data["replies"][0]["op_reply"] is None
    assert env.client.get("/widget/api/browse/thread", params={"uri": "nope"}, headers=auth()).status_code == 400


def test_profile_and_posts(env):
    add_account(env)

    async def seed():
        await env.repository.save_remote_account(RemoteAccount(REMOTE_DID, "carol.example.org", "https://pds.example.net", "@at_b:example.org", REMOTE_ROOM))
        await env.repository.add_follow(OWN_DID, REMOTE_DID, "3kfollow")

    _run(env, seed())
    data = env.client.get("/widget/api/browse/profile", params={"actor": "@carol.example.org"}, headers=auth()).json()
    assert data["did"] == REMOTE_DID and data["is_following"] and data["room_id"] == REMOTE_ROOM
    assert '<a href="https://example.org"' in data["bio_html"] and "<br>" in data["bio_html"]
    assert env.client.get("/widget/api/browse/profile", params={"actor": "nobody.example.org"}, headers=auth()).status_code == 404
    posts = env.client.get("/widget/api/browse/profile/posts", params={"actor": REMOTE_DID}, headers=auth()).json()
    assert posts["posts"][0]["content_html"] == "mine"


def test_import_needs_a_profile_room(env):
    body = {"room_id": WIDGET_ROOM, "url": "https://bsky.app/profile/carol.example.org/post/3kpost"}

    def context():
        return env.client.get("/widget/api/context", params={"room_id": WIDGET_ROOM}, headers=auth()).json()["can_import"]

    assert context() is False
    add_account(env, profile_room=False)
    refused = env.client.post("/widget/api/import", json=body, headers=auth())
    assert refused.status_code == 403 and "create profile" in refused.json()["detail"]
    assert context() is False and env.calls.imported == []


def test_the_import_command_follows_the_same_rule(env, monkeypatch):
    from bridge import commands

    said = []

    async def notice(request, room_id, text, **kwargs):
        said.append(text)

    monkeypatch.setattr(commands, "notice", notice)
    url = "https://bsky.app/profile/carol.example.org/post/3kpost"
    request = SimpleNamespace(app=env.app)
    _run(env, commands._handle_import(request, sender=USER, room_id=WIDGET_ROOM, argument=url))
    assert said == [commands.import_needs_profile(env.config)]


def test_actions_are_only_for_this_homeservers_users(env):
    outsider = auth("@eve:elsewhere.example")
    for path in ("create_profile", "follow", "import", "link_profile"):
        assert env.client.post(f"/widget/api/{path}", json={"room_id": WIDGET_ROOM}, headers=outsider).status_code == 403
    assert env.client.post("/widget/api/known/posts", json={"uris": []}, headers=outsider).status_code == 200
    assert env.client.post("/widget/api/follow", json={"room_id": WIDGET_ROOM}).status_code == 401


def test_import_returns_where_the_post_is(env):
    add_account(env)
    assert env.client.get("/widget/api/context", params={"room_id": WIDGET_ROOM}, headers=auth()).json()["can_import"] is True
    response = env.client.post(
        "/widget/api/import", json={"room_id": WIDGET_ROOM, "url": "https://bsky.app/profile/carol.example.org/post/3kpost"},
        headers=auth(),
    )
    assert response.json() == {"ok": True, "room_id": REMOTE_ROOM, "event_id": "$imported"}
    assert env.calls.imported == [POST_URI]


# -- Profile ---------------------------------------------------------------------------------


def test_own_profile_and_edit(env):
    assert env.client.get("/widget/api/profile", headers=auth()).json() == {"has_profile": False}
    assert env.client.post("/widget/api/profile", json={"display_name": "A"}, headers=auth()).status_code == 400
    add_account(env)
    env.synapse.state[(PROFILE_ROOM, "m.room.name", "")] = {"name": "Alice"}
    data = env.client.get("/widget/api/profile", headers=auth()).json()
    assert data["has_profile"] and data["handle"] == "alice.example.org" and data["room_name"] == "Alice"
    assert data["indexed"] is False  # the stand-in AppView doesn't know this account
    assert data["display_name"] == "alice.example.org" and data["avatar_url"] is None


def test_own_profile_from_the_pds_when_the_appview_wont_show_it(env, monkeypatch):
    from bridge.atproto import cbor
    from bridge.atproto.cid import CID

    add_account(env)
    avatar = CID.for_raw(b"avatar")
    record = {"$type": "app.bsky.actor.profile", "displayName": "Alice", "description": "hi there",
              "avatar": {"$type": "blob", "ref": avatar, "mimeType": "image/jpeg", "size": 6}}

    async def get_record(did, collection, rkey):
        assert (did, collection, rkey) == (OWN_DID, "app.bsky.actor.profile", "self")
        return None, cbor.encode(record)

    monkeypatch.setattr(env.client.app.state.pds, "get_record", get_record, raising=False)
    data = env.client.get("/widget/api/profile", headers=auth()).json()
    assert data["indexed"] is False and data["display_name"] == "Alice" and "hi there" in data["bio_html"]
    assert data["avatar_url"].endswith(f"/xrpc/com.atproto.sync.getBlob?did={OWN_DID.replace(':', '%3A')}&cid={avatar}")
    assert data["banner_url"] is None

    response = env.client.post("/widget/api/profile", json={"display_name": " Alice B ", "bio": "hi"}, headers=auth())
    assert response.status_code == 200
    assert (PROFILE_ROOM, "m.room.name", {"name": "Alice B"}) in env.synapse.state_writes
    assert (PROFILE_ROOM, "m.room.topic", {"topic": "hi"}) in env.synapse.state_writes
    assert env.calls.synced == [OWN_DID]
    assert env.client.post("/widget/api/profile", json={"bio": "x" * 300}, headers=auth()).status_code == 400

    response = env.client.post("/widget/api/upload_avatar", content=b"\x89PNG", headers={**auth(), "Content-Type": "image/png"})
    assert response.status_code == 200
    assert (PROFILE_ROOM, "m.room.avatar", {"url": "mxc://example.org/uploaded"}) in env.synapse.state_writes
    bad = env.client.post("/widget/api/upload_avatar", content=b"x", headers={**auth(), "Content-Type": "text/plain"})
    assert bad.status_code == 400


def test_notification_settings(env):
    data = env.client.get("/widget/api/notification_settings", headers=auth()).json()
    keys = [s["key"] for s in data["settings"]]
    assert keys[0] == "notification_mentions" and "notify_likes" in keys and "notify_quotes" in keys
    assert all(s["value"] is True and s["label"] for s in data["settings"])
    response = env.client.post("/widget/api/notification_settings", json={"key": "notify_likes", "value": False}, headers=auth())
    assert response.status_code == 200 and response.json()["message"] == "notify_likes is now off."
    after = {s["key"]: s["value"] for s in env.client.get("/widget/api/notification_settings", headers=auth()).json()["settings"]}
    assert after["notify_likes"] is False and after["notify_reposts"] is True
    bad = env.client.post("/widget/api/notification_settings", json={"key": "hide_followers", "value": True}, headers=auth())
    assert bad.status_code == 400


def test_general_settings(env):
    [setting] = env.client.get("/widget/api/general_settings", headers=auth()).json()["settings"]
    assert setting["key"] == "auto_decrypt_media" and setting["value"] is False and setting["label"]
    assert env.client.post("/widget/api/general_settings", json={"key": "auto_decrypt_media", "value": True}, headers=auth()).status_code == 200
    assert env.client.get("/widget/api/general_settings", headers=auth()).json()["settings"][0]["value"] is True
    bad = env.client.post("/widget/api/general_settings", json={"key": "notify_likes", "value": True}, headers=auth())
    assert bad.status_code == 400


# -- Settings ------------------------------------------------------------------------------


def test_recovery_rooms_and_rejoin(env):
    add_account(env)

    async def seed():
        await env.repository.set_user_space(USER, "!space:example.org")

    _run(env, seed())
    data = env.client.get("/widget/api/recovery_rooms", headers=auth()).json()
    assert data["profile"] == {"room_id": PROFILE_ROOM, "status": "open", "identity": "@alice.example.org"}
    assert data["space"] == {"room_id": "!space:example.org", "status": "rejoin"}
    assert data["notifications"]["status"] == "not_created"
    assert env.client.post("/widget/api/rejoin_room", json={"kind": "space"}, headers=auth()).json() == {"ok": True}
    assert ("!space:example.org", USER) in env.synapse.invites
    assert env.client.post("/widget/api/rejoin_room", json={"kind": "notifications"}, headers=auth()).status_code == 404
    assert env.client.post("/widget/api/rejoin_room", json={"kind": "other"}, headers=auth()).status_code == 400


# -- Admin --------------------------------------------------------------------------------------


def test_admin_routes_refuse_non_admins(env):
    for method, path in (
        ("get", "/widget/api/admin/identities"), ("get", "/widget/api/admin/rooms"),
        ("get", "/widget/api/admin/backstage_space"), ("post", "/widget/api/admin/backstage_space/invite"),
        ("get", "/widget/api/admin/settings"), ("post", "/widget/api/admin/settings/bridge.chat_rooms_as_dms"),
        ("post", "/widget/api/admin/settings/bridge.chat_rooms_as_dms/reset"), ("post", "/widget/api/admin/room_invite"),
    ):
        assert getattr(env.client, method)(path, headers=auth(USER)).status_code == 403, path


def test_admin_identities_and_rooms(env):
    add_account(env)

    async def seed():
        await env.repository.save_remote_account(RemoteAccount(REMOTE_DID, "carol.example.org", "https://pds.example.net", "@at_b:example.org", REMOTE_ROOM))
        await env.repository.set_notifications_room(USER, "!notes:example.org")

    _run(env, seed())
    identities = env.client.get("/widget/api/admin/identities", headers=auth(ADMIN)).json()["identities"]
    assert identities == [{
        "did": OWN_DID, "handle": "alice.example.org", "owner_matrix_id": USER, "room_id": PROFILE_ROOM,
        "registered": True, "active": True, "created_at": "2026-11-27",
    }]
    assert "signing_key_hex" not in json.dumps(identities)
    rooms = env.client.get("/widget/api/admin/rooms", headers=auth(ADMIN)).json()["rooms"]
    assert {(r["kind"], r["room_id"]) for r in rooms} == {
        ("Profile", PROFILE_ROOM), ("Notifications", "!notes:example.org"), ("Remote User", REMOTE_ROOM),
    }


def test_admin_is_invited_into_a_room(env):
    response = env.client.post("/widget/api/admin/room_invite", json={"room": REMOTE_ROOM}, headers=auth(ADMIN))
    assert response.json() == {"ok": True}
    assert (REMOTE_ROOM, ADMIN) in env.synapse.invites
    assert env.client.post("/widget/api/admin/room_invite", json={"room": "#alias:example.org"}, headers=auth(ADMIN)).status_code == 400


def test_backstage_space_card(env):
    assert env.client.get("/widget/api/admin/backstage_space", headers=auth(ADMIN)).json() == {"enabled": False, "room_id": None}
    assert env.client.post("/widget/api/admin/backstage_space/invite", headers=auth(ADMIN)).status_code == 409
    env.app.state.config = dataclasses.replace(
        env.config, bridge=dataclasses.replace(env.config.bridge, backstage_space_enabled=True)
    )
    assert env.client.get("/widget/api/admin/backstage_space", headers=auth(ADMIN)).json() == {
        "enabled": True, "room_id": "!backstage:example.org",
    }
    response = env.client.post("/widget/api/admin/backstage_space/invite", headers=auth(ADMIN))
    assert response.json() == {"ok": True, "room_id": "!backstage:example.org"}
    assert ("!backstage:example.org", ADMIN) in env.synapse.invites
    assert env.synapse.created == 1


def test_admin_settings_list_set_reset(env):
    data = env.client.get("/widget/api/admin/settings", headers=auth(ADMIN)).json()
    assert data["overrides_enabled"] is True
    by_key = {item["key"]: item for item in data["settings"]}
    assert by_key["appservice.as_token"]["value"] is None and by_key["appservice.as_token"]["sensitive"]
    assert "as-secret" not in json.dumps(data) and "hs-secret" not in json.dumps(data)
    assert by_key["bridge.domain"]["editable"] is False
    assert by_key["appservice.other_command_prefixes"]["value"] == [";"]

    response = env.client.post("/widget/api/admin/settings/atproto.catchup_minutes", json={"value": 0}, headers=auth(ADMIN))
    assert response.json() == {"key": "atproto.catchup_minutes", "value": 0, "source": "database"}
    assert env.app.state.config.atproto.catchup_minutes == 0
    assert env.app.state.base_config.atproto.catchup_minutes == 5
    item = next(i for i in env.client.get("/widget/api/admin/settings", headers=auth(ADMIN)).json()["settings"] if i["key"] == "atproto.catchup_minutes")
    assert item["source"] == "database" and item["value"] == 0

    for key, value in (("bridge.domain", "x.example"), ("atproto.catchup_minutes", "soon"), ("appservice.command_prefix", ";")):
        assert env.client.post(f"/widget/api/admin/settings/{key}", json={"value": value}, headers=auth(ADMIN)).status_code == 400
    assert env.client.post("/widget/api/admin/settings/atproto.catchup_minutes", json={}, headers=auth(ADMIN)).status_code == 400

    response = env.client.post("/widget/api/admin/settings/atproto.catchup_minutes/reset", headers=auth(ADMIN))
    assert response.json() == {"key": "atproto.catchup_minutes", "value": 5, "source": "config"}
    assert env.app.state.config.atproto.catchup_minutes == 5


def test_admin_settings_kill_switch(env):
    async def seed():
        await env.repository.set_value(KEY_PREFIX + "bridge.chat_rooms_as_dms", "true")

    _run(env, seed())
    locked = dataclasses.replace(env.config, bridge=dataclasses.replace(env.config.bridge, allow_db_setting_overrides=False))
    env.app.state.base_config = env.app.state.config = locked
    data = env.client.get("/widget/api/admin/settings", headers=auth(ADMIN)).json()
    assert data["overrides_enabled"] is False
    assert not any(item["editable"] for item in data["settings"])
    assert all(item["source"] == "config" for item in data["settings"])
    for path in ("/widget/api/admin/settings/bridge.chat_rooms_as_dms", "/widget/api/admin/settings/bridge.chat_rooms_as_dms/reset"):
        assert env.client.post(path, json={"value": False}, headers=auth(ADMIN)).status_code == 400
    assert _run(env, env.repository.get_value(KEY_PREFIX + "bridge.chat_rooms_as_dms")) == "true"  # kept, not deleted


def test_browsing_is_limited_and_fetched_once(env) -> None:
    bridge = replace(env.config.bridge, widget_requests_per_minute=3)
    env.app.state.config = replace(env.config, bridge=bridge)
    headers = {"Authorization": "Bearer " + widget._new_session(ADMIN)}
    answers = [
        env.client.get("/widget/api/browse/timeline", params={"feed": "discover"}, headers=headers) for _ in range(4)
    ]
    assert [a.status_code for a in answers] == [200, 200, 200, 429]
    assert [method for method, _ in env.calls.public] == ["app.bsky.feed.getFeed"]
    assert env.client.get("/widget/api/following", headers=headers).status_code == 200


# -- what the page asks about posts and accounts it loaded itself -----------------------------


def _headers(user=ADMIN):
    return {"Authorization": "Bearer " + widget._new_session(user)}


def test_known_posts(env, monkeypatch) -> None:
    async def located(app, uri):
        return PostRef(uri, "cid", REMOTE_ROOM, "$there", "@at_x:example.org", uri, "cid") if uri == POST_URI else None

    monkeypatch.setattr(browse, "locate_post_by_uri", located)
    answer = env.client.post("/widget/api/known/posts", json={"uris": [POST_URI, REPLY_URI, POST_URI]}, headers=_headers())
    assert answer.json() == {"known": {POST_URI: {"room_id": REMOTE_ROOM, "event_id": "$there"}}}
    assert env.calls.public == []
    for bad in ({}, {"uris": "x"}, {"uris": [1]}, {"uris": ["x"] * 201}, []):
        assert env.client.post("/widget/api/known/posts", json=bad, headers=_headers()).status_code == 400
    assert env.client.post("/widget/api/known/posts", json={"uris": []}).status_code == 401


def test_known_account_matches_the_whole_profile(env) -> None:
    whole = env.client.get("/widget/api/browse/profile", params={"actor": REMOTE_DID}, headers=_headers()).json()
    env.calls.public.clear()
    known = env.client.get("/widget/api/known/account", params={"did": REMOTE_DID}, headers=_headers()).json()
    assert known == {key: whole[key] for key in known} and "is_following" in known
    assert env.calls.public == []
    assert env.client.get("/widget/api/known/account", params={"did": "nope"}, headers=_headers()).status_code == 400
    assert env.client.get("/widget/api/known/account", params={"did": REMOTE_DID}).status_code == 401


def test_search_leaves_out_accounts_the_page_found(env) -> None:
    answer = env.client.get("/widget/api/browse/search", params={"q": "cat", "accounts_too": "false"}, headers=_headers())
    assert answer.json()["accounts"] == [] and env.calls.public == []


def test_the_page_can_ask_bluesky_itself(env) -> None:
    page = _page_text(env.client)
    assert "/*DIRECT_JS*/" not in page and "https://public.api.bsky.app" in page


# -- without a profile ------------------------------------------------------------------------


def test_the_default_profile_is_described(env, monkeypatch):
    def profile(user=USER):
        return env.client.get("/widget/api/context", params={"room_id": WIDGET_ROOM}, headers=auth(user)).json()["profile"]

    async def get_profile(user_id):
        return {"displayname": "Alice A", "avatar_url": "mxc://example.org/pic"}

    monkeypatch.setattr(env.synapse, "get_profile", get_profile, raising=False)
    assert profile() == {
        "access": "eligible", "handle": "@alice.example.org", "problem": None, "custom": True, "domain_handle": None,
        "display_name": "Alice A",
        "matrix": {"display_name": "Alice A", "avatar_mxc": "mxc://example.org/pic", "banner_mxc": None},
        "link_bot": "@bluesky:example.org", "sibling_bots": [], "create_v2": True,
    }
    monkeypatch.setattr(env.app.state.handle_policy, "check", lambda label, owner=None: SimpleNamespace(message="Reserved."))
    assert profile()["problem"] == "Reserved."
    add_account(env)
    assert profile()["problem"] is None


def test_the_context_names_the_active_identity(env):
    add_account(env)
    work = replace(_work_account(), did="did:plc:workworkworkworkworkwork")
    _run(env, env.repository.create_account(work))

    def context():
        return env.client.get("/widget/api/context", headers=auth()).json()

    first = context()
    assert first["own_handle"] == "alice.example.org"
    assert [(i["handle"], i["active"], i["has_profile_room"]) for i in first["identities"]] == [
        ("alice.example.org", True, True), ("work.example.org", False, False),
    ]
    _run(env, env.repository.set_active_did(USER, work.did))
    assert context()["own_handle"] == "work.example.org"
    assert [i["active"] for i in context()["identities"]] == [False, True]


def _work_account():
    return Account(
        did="", matrix_user_id=USER, label="work", signing_key_hex="00" * 32, genesis_operation="{}",
        plc_registered=True, active=True, rev="", commit_cid="", commit_block=b"", data_cid="", created_at="2026-11-28",
    )


def test_only_an_avatar_image_is_served(env, monkeypatch):
    kind = {"type": "image/png"}

    async def get_profile(user_id):
        return {"avatar_url": "mxc://example.org/pic"}

    async def download_media(mxc):
        return SimpleNamespace(content=b"data", content_type=kind["type"])

    monkeypatch.setattr(env.synapse, "get_profile", get_profile, raising=False)
    monkeypatch.setattr(env.synapse, "download_media", download_media, raising=False)
    answer = env.client.get("/widget/api/my_avatar", headers=auth())
    assert answer.content == b"data" and answer.headers["x-content-type-options"] == "nosniff"
    for other in ("image/svg+xml", "text/html"):
        kind["type"] = other
        assert env.client.get("/widget/api/my_avatar", headers=auth()).status_code == 404
    assert env.client.get("/widget/api/my_avatar").status_code == 401


# -- opened on its own, without a room --------------------------------------------------------


def test_without_a_room(env):
    assert "room" not in env.client.get("/widget/api/context", headers=auth()).json()
    answer = env.client.post("/widget/api/follow", json={"room_id": "", "handle": "carol.example.org"}, headers=auth()).json()
    assert answer["ok"] and any("create profile" in m for m in answer["messages"])
    for about_a_room in ("backfill", "replace_room", "link_profile", "unlink_profile", "delete_profile"):
        assert env.client.post(f"/widget/api/{about_a_room}", json={"room_id": ""}, headers=auth()).status_code == 400
        assert env.client.post(f"/widget/api/{about_a_room}", json={"room_id": "!other:example.org"}, headers=auth()).status_code == 403
    assert env.client.post("/widget/api/follow", json={"room_id": ""}).status_code == 401


def test_choosing_a_room(env):
    def chosen(room):
        return env.client.get("/widget/api/room", params={"room": room}, headers=auth())

    assert env.client.get("/widget/api/rooms", headers=auth()).json() == {"rooms": []}
    add_account(env)
    [own] = [r for r in env.client.get("/widget/api/rooms", headers=auth()).json()["rooms"] if r["kind"] == "Your profile"]
    assert own["room_id"] == PROFILE_ROOM
    profile = chosen(PROFILE_ROOM).json()
    assert profile["kind"] == "profile" and profile["is_owner"] and profile["room_id"] == PROFILE_ROOM
    assert chosen(f"https://matrix.to/#/{PROFILE_ROOM}?via=example.org").json() == profile
    assert chosen(WIDGET_ROOM).json()["kind"] == "unmanaged"
    assert chosen("!other:example.org").status_code == 403
    assert chosen("nothing").status_code == 400 and chosen("!a/../../x:example.org").status_code == 400
    assert env.client.get("/widget/api/room", params={"room": PROFILE_ROOM}).status_code == 401


def test_a_grant_makes_a_user_of_another_homeserver_a_user(env, monkeypatch):
    from bridge import widget_outsiders

    async def verify(request, server, token):
        return "@u:them.example"

    monkeypatch.setattr(widget_outsiders, "verify", verify)
    config = env.app.state.config
    monkeypatch.setattr(env.app.state, "config", replace(config, bridge=replace(config.bridge, widget_other_homeservers=True)))
    _run(env, env.repository.add_third_party_allow("mxid", "@u:them.example", "full", granted_by=ADMIN, now="t"))
    answer = env.client.post("/widget/api/session", json={"access_token": "t", "matrix_server_name": "them.example"}).json()
    assert answer["outsider"] is False
    headers = {"Authorization": f"Bearer {answer['session_id']}"}
    context = env.client.get("/widget/api/context", headers=headers).json()
    assert context["profile"]["access"] == "eligible" and context["profile"]["handle"] == "@u--them-example.example.org"
    assert context["identities"] == []
    follow = lambda: env.client.post("/widget/api/follow", json={"room_id": "", "handle": ""}, headers=headers)
    assert follow().status_code == 200
    # Taken away: their actions are refused at once.
    _run(env, env.repository.set_third_party_ban("@u:them.example", granted_by=ADMIN, now="t"))
    assert follow().status_code == 403


# Signing in to one's own Bluesky account from the page.


def test_client_metadata_names_the_address_it_is_served_at(env):
    answer = env.client.get("/widget/api/direct_login/client_metadata.json", headers={"Host": "pds.example.org"})
    assert answer.status_code == 200
    data = answer.json()
    assert data["client_id"] == "https://pds.example.org/widget/api/direct_login/client_metadata.json"
    assert data["redirect_uris"] == ["https://pds.example.org/widget/api/direct_login/callback"]
    assert data["scope"] == "atproto transition:generic" and data["dpop_bound_access_tokens"] is True
    assert data["token_endpoint_auth_method"] == "none" and data["application_type"] == "web"
    # Another address isn't made up from the Host header: the primary's is named.
    other = env.client.get("/widget/api/direct_login/client_metadata.json", headers={"Host": "evil.example.net"}).json()
    assert other["client_id"] == data["client_id"]


def test_client_metadata_on_an_additional_domain(env):
    env.app.state.handle_policy = SimpleNamespace(additional_base_urls=["https://pds.example.com"])
    data = env.client.get("/widget/api/direct_login/client_metadata.json", headers={"Host": "pds.example.com"}).json()
    assert data["client_id"] == "https://pds.example.com/widget/api/direct_login/client_metadata.json"
    assert data["redirect_uris"] == ["https://pds.example.com/widget/api/direct_login/callback"]


def test_the_sign_in_code_goes_once_to_who_asked(env):
    state = env.client.post("/widget/api/direct_login/start", headers=auth()).json()["state"]
    code = lambda user=USER: env.client.get("/widget/api/direct_login/code", params={"state": state}, headers=auth(user))
    assert code().json() == {"code": None, "iss": None, "error": False}
    assert code(STRANGER).status_code == 404
    page = env.client.get("/widget/api/direct_login/callback", params={"code": "C<script>", "state": state, "iss": "https://auth.example.org"})
    assert page.status_code == 200 and "Signed in" in page.text and "<script>" not in page.text
    env.client.get("/widget/api/direct_login/callback", params={"code": "SECOND", "state": state})
    assert code().json() == {"code": "C<script>", "iss": "https://auth.example.org", "error": False}
    assert code().status_code == 404


def test_a_refused_sign_in_says_so(env):
    state = env.client.post("/widget/api/direct_login/start", headers=auth()).json()["state"]
    page = env.client.get("/widget/api/direct_login/callback", params={"error": "access_denied", "state": state})
    assert "cancelled" in page.text
    assert env.client.get("/widget/api/direct_login/code", params={"state": state}, headers=auth()).json()["error"] is True
    assert "cancelled" in env.client.get("/widget/api/direct_login/callback", params={"code": "x", "state": "nope"}).text


def test_a_sign_in_expires(env):
    state = env.client.post("/widget/api/direct_login/start", headers=auth()).json()["state"]
    browse._DIRECT_LOGINS[state]["expires"] = 0
    assert env.client.get("/widget/api/direct_login/code", params={"state": state}, headers=auth()).status_code == 404
    assert state not in browse._DIRECT_LOGINS
    assert env.client.post("/widget/api/direct_login/start").status_code == 401
