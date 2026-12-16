"""The widget's post buttons (bridge.widget_actions): what the user did to
posts, bringing a post into Matrix for a reply, repost or quote, likes
straight on Bluesky, and replies the bot carries for the user.

Run with: python -m pytest tests
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import bridge.widget_actions as actions
from bridge.commands import bot_mxid
from bridge.post_lookup import PostRef
from bridge.repository import RecordRow
from tests import test_widget_api as base
from tests.test_widget_api import OWN_DID, POST_URI, PROFILE_ROOM, REMOTE_ROOM, USER, add_account, auth

# The widget API's stand-in homeserver and app, with these routes added.
env = base.env

GHOST = "@at_carol:example.org"
POST_EVENT = "$post"
ROOT_EVENT = "$root"
LIKE = "app.bsky.feed.like"
REPOST = "app.bsky.feed.repost"


@pytest.fixture
def act(env, monkeypatch):
    synapse = env.synapse
    synapse.events = {
        (REMOTE_ROOM, POST_EVENT): {
            "type": "m.room.message", "sender": GHOST, "event_id": POST_EVENT,
            "content": {"msgtype": "m.text", "body": "hello",
                        "m.relates_to": {"rel_type": "m.thread", "event_id": ROOT_EVENT}},
        },
    }
    synapse.relations = {}
    synapse.sent = []

    async def get_event(room_id, event_id, *, as_user_id, decrypt=False):
        return synapse.events.get((room_id, event_id))

    async def get_relations(room_id, event_id, rel_type, *, as_user_id, limit=100):
        return synapse.relations.get((room_id, event_id), [])

    async def send_message_event(room_id, content, *, as_user_id, **kwargs):
        synapse.sent.append((room_id, content, as_user_id))
        return f"$sent{len(synapse.sent)}"

    synapse.get_event = get_event
    synapse.get_relations = get_relations
    synapse.send_message_event = send_message_event

    mirrored: dict[str, PostRef] = {}
    calls = SimpleNamespace(imported=[], published=[], refreshed=[], publish_result=[{"uri": "at://x", "cid": "y"}])

    async def locate(app, uri):
        return mirrored.get(uri)

    async def import_post(app, uri, **kwargs):
        calls.imported.append(uri)
        mirrored[uri] = PostRef(uri, "bafypost", REMOTE_ROOM, POST_EVENT, GHOST, uri, "bafypost")
        return mirrored[uri]

    async def publish(request, account, event, *, reply_to=None, **kwargs):
        calls.published.append((account.did, event, reply_to))
        return calls.publish_result

    async def cid_from_network(app, uri):
        return "bafynetwork"

    monkeypatch.setattr(actions, "locate_post_by_uri", locate)
    monkeypatch.setattr(actions, "import_post", import_post)
    monkeypatch.setattr(actions, "publish_event_as_posts", publish)
    monkeypatch.setattr(actions, "_cid_from_network", cid_from_network)
    monkeypatch.setattr(actions, "refresh_counts", lambda app, uri, **kwargs: calls.refreshed.append(uri))

    repository = env.repository

    async def apply_writes(did, writes):
        upserts = [
            RecordRow(did, w.collection, w.rkey, "bafyrecord", json.dumps({"kind": "inline", "record": w.record}), w.matrix_event_id)
            for w in writes if w.action == "create"
        ]
        deletes = [(w.collection, w.rkey) for w in writes if w.action == "delete"]
        await repository.commit_repo(did, rev="r", commit_cid="c", commit_block=b"", data_cid="d", upserts=upserts, deletes=deletes)

    keys = iter(range(1000))
    env.app.state.pds.apply_writes = apply_writes
    env.app.state.pds.next_record_key = lambda: f"3k{next(keys)}"
    env.app.include_router(actions.router)
    return SimpleNamespace(env=env, synapse=synapse, mirrored=mirrored, calls=calls, bot=bot_mxid(env.config))


def _post(act, path, body, user=USER):
    return act.env.client.post(f"/widget/api/post/{path}", json=body, headers=auth(user))


def _record(act, collection, rkey, *, event_id=None, uri=POST_URI):
    source = json.dumps({"kind": "inline", "record": {"$type": collection, "subject": {"uri": uri, "cid": "bafypost"}}})
    base._run(act.env, act.env.repository.commit_repo(
        OWN_DID, rev="r", commit_cid="c", commit_block=b"", data_cid="d",
        upserts=[RecordRow(OWN_DID, collection, rkey, "bafyrecord", source, event_id)], deletes=[],
    ))


def _records(act, collection):
    return [r for r in base._run(act.env, act.env.repository.list_records(OWN_DID)) if r.collection == collection]


def _mirror(act):
    act.mirrored[POST_URI] = PostRef(POST_URI, "bafypost", REMOTE_ROOM, POST_EVENT, GHOST, POST_URI, "bafypost")


# -- mine ------------------------------------------------------------------------------------


def test_mine_without_an_identity_knows_nothing(act):
    response = _post(act, "mine", {"uris": [POST_URI]})
    assert response.status_code == 200
    assert response.json()["posts"][POST_URI] == {"like": None, "repost": None, "reactions": [], "reacts": False}


def test_mine_finds_likes_and_reposts_with_what_undoes_them(act):
    add_account(act.env)
    _mirror(act)
    # A like made on Bluesky only, and a repost from a card in the Profile Room.
    _record(act, LIKE, "3klike")
    _record(act, REPOST, "3krepost", event_id="$card")
    act.synapse.events[(PROFILE_ROOM, "$card")] = {"type": "m.room.message", "sender": USER}
    # A 🔁 reaction's repost leaves a card of the bridge's in the Profile Room.
    _record(act, REPOST, "3krepost2", event_id="$reaction")
    act.synapse.events[(REMOTE_ROOM, "$reaction")] = {"type": "m.reaction", "sender": USER}
    base._run(act.env, act.env.repository.set_value("event_card:$reaction", f"{PROFILE_ROOM}|$botcard"))

    mine = _post(act, "mine", {"uris": [POST_URI, POST_URI]}).json()["posts"][POST_URI]
    assert mine["like"] == {"events": []}
    assert mine["repost"] == {"events": [
        {"room_id": PROFILE_ROOM, "event_id": "$card"},
        {"room_id": REMOTE_ROOM, "event_id": "$reaction"},
        {"room_id": PROFILE_ROOM, "event_id": "$botcard"},
    ]}
    assert mine["room_id"] == REMOTE_ROOM and mine["event_id"] == POST_EVENT and mine["member"] is False
    assert mine["reacts"] is False


def test_mine_reads_reactions_in_a_room_the_user_is_in(act):
    add_account(act.env)
    _mirror(act)
    act.synapse.members[REMOTE_ROOM] = {USER}
    act.synapse.relations[(REMOTE_ROOM, POST_EVENT)] = [
        {"type": "m.reaction", "sender": USER, "event_id": "$like", "content": {"m.relates_to": {"key": "\U0001F44D\U0001F3FD"}}},
        {"type": "m.reaction", "sender": USER, "event_id": "$party", "content": {"m.relates_to": {"key": "\U0001F389"}}},
        {"type": "m.reaction", "sender": "@else:example.org", "event_id": "$other", "content": {"m.relates_to": {"key": "\U0001F525"}}},
    ]
    mine = _post(act, "mine", {"uris": [POST_URI]}).json()["posts"][POST_URI]
    assert mine["member"] is True
    assert mine["like"] == {"events": [{"room_id": REMOTE_ROOM, "event_id": "$like"}]}
    assert mine["reactions"] == [{"key": "\U0001F389", "events": [{"room_id": REMOTE_ROOM, "event_id": "$party"}]}]


def test_mine_refuses_too_many(act):
    assert _post(act, "mine", {"uris": ["x"] * 101}).status_code == 400


# -- prepare ---------------------------------------------------------------------------------


def test_reposting_needs_a_profile_room(act):
    add_account(act.env, profile_room=False)
    refused = _post(act, "prepare", {"uri": POST_URI, "purpose": "repost"})
    assert refused.status_code == 403 and "create profile" in refused.json()["detail"]
    assert act.calls.imported == []


def test_replying_needs_an_identity_but_no_profile_room(act):
    refused = _post(act, "prepare", {"uri": POST_URI, "purpose": "reply"})
    assert refused.status_code == 403 and "Bluesky identity" in refused.json()["detail"]
    add_account(act.env, profile_room=False)
    response = _post(act, "prepare", {"uri": POST_URI, "purpose": "reply"})
    assert response.status_code == 200 and act.calls.imported == [POST_URI]
    assert response.json()["profile_room"] is None


def test_prepare_imports_once_and_says_where(act):
    add_account(act.env)
    act.synapse.state[(REMOTE_ROOM, "m.room.member", GHOST)] = {"membership": "join", "displayname": "Carol"}
    first = _post(act, "prepare", {"uri": POST_URI, "purpose": "quote"}).json()
    assert first == {
        "room_id": REMOTE_ROOM, "event_id": POST_EVENT, "thread_root": ROOT_EVENT, "member": False,
        "sender": GHOST, "displayname": "", "content": act.synapse.events[(REMOTE_ROOM, POST_EVENT)]["content"],
        "via": ["example.org"], "profile_room": PROFILE_ROOM,
    }
    _post(act, "prepare", {"uri": POST_URI, "purpose": "repost"})
    assert act.calls.imported == [POST_URI]


def test_prepare_checks_what_it_is_asked(act):
    add_account(act.env)
    assert _post(act, "prepare", {"uri": "https://bsky.app/profile/x/post/y", "purpose": "reply"}).status_code == 400
    assert _post(act, "prepare", {"uri": POST_URI, "purpose": "boost"}).status_code == 400


# -- react -----------------------------------------------------------------------------------


def test_a_like_goes_straight_to_bluesky_and_undoes(act):
    add_account(act.env)
    assert _post(act, "react", {"uri": POST_URI, "key": "\U0001F389"}).status_code == 400
    assert _post(act, "react", {"uri": POST_URI, "key": "\U0001F44D"}).json() == {"ok": True}
    assert _post(act, "react", {"uri": POST_URI, "key": "\U0001F44D️"}).json() == {"ok": True}
    likes = _records(act, LIKE)
    assert len(likes) == 1 and likes[0].matrix_event_id is None
    assert json.loads(likes[0].source)["record"]["subject"] == {"uri": POST_URI, "cid": "bafynetwork"}
    assert _post(act, "mine", {"uris": [POST_URI]}).json()["posts"][POST_URI]["like"] == {"events": []}

    assert _post(act, "react", {"uri": POST_URI, "key": "\U0001F44D", "undo": True}).json() == {"ok": True}
    assert _records(act, LIKE) == []
    assert act.calls.refreshed == [POST_URI, POST_URI]


def test_liking_needs_an_identity(act):
    assert _post(act, "react", {"uri": POST_URI, "key": "\U0001F44D"}).status_code == 403


# -- reply -----------------------------------------------------------------------------------


def test_the_bot_carries_a_reply_and_it_goes_out_as_the_users(act):
    add_account(act.env)
    act.synapse.state[(PROFILE_ROOM, "m.room.name", "")] = {"name": "Alice"}
    act.synapse.state[(PROFILE_ROOM, "m.room.avatar", "")] = {"url": "mxc://example.org/alice"}
    _mirror(act)
    response = _post(act, "reply", {"uri": POST_URI, "content": {"body": "hi there", "formatted_body": "<b>hi</b> there"}})
    assert response.json() == {"room_id": REMOTE_ROOM, "event_id": "$sent1"}
    room_id, content, sender = act.synapse.sent[0]
    assert room_id == REMOTE_ROOM and sender == act.bot
    assert content["m.relates_to"] == {
        "rel_type": "m.thread", "event_id": ROOT_EVENT, "is_falling_back": False, "m.in_reply_to": {"event_id": POST_EVENT},
    }
    assert content["com.beeper.per_message_profile"] == {"id": USER, "displayname": "Alice", "avatar_url": "mxc://example.org/alice"}
    assert content["formatted_body"] == "<b>hi</b> there" and content["m.mentions"] == {}
    did, event, reply_to = act.calls.published[0]
    assert did == OWN_DID and event["sender"] == USER and event["event_id"] == "$sent1" and reply_to.uri == POST_URI
    assert act.calls.imported == []


def test_a_reply_that_cant_be_published_says_so(act):
    add_account(act.env)
    act.calls.publish_result = None
    response = _post(act, "reply", {"uri": POST_URI, "content": {"body": "hi"}})
    assert response.status_code == 502 and "couldn't be published" in response.json()["detail"]
    assert act.calls.imported == [POST_URI]


def test_a_reply_needs_words(act):
    add_account(act.env)
    assert _post(act, "reply", {"uri": POST_URI, "content": {"body": "  "}}).status_code == 400


# -- the page and its context ----------------------------------------------------------------


def test_context_names_the_profile_room(act):
    add_account(act.env)
    context = act.env.client.get("/widget/api/context", headers=auth()).json()
    assert context["profile_room"] == PROFILE_ROOM


def test_page_has_the_post_buttons(act):
    page = base._page_text(act.env.client)
    for marker in ("function buttonsFor", "/widget/api/post/mine", "/widget/api/post/prepare", "/widget/api/post/react",
                   "/widget/api/post/reply", "bluesky-bridge-cross-post-replies"):
        assert marker in page


def test_page_reposts_into_matrix_without_the_bridge(act):
    page = base._page_text(act.env.client)
    for marker in ("function inMatrixOnly", "linkCardContent(", "bluesky-bridge-matrix-reposts", "bluesky-bridge-repost-room",
                   "Default Repost Room", "openHavenCreateProfile"):
        assert marker in page


def test_a_reply_can_carry_a_file(act):
    add_account(act.env)
    _mirror(act)
    media = {"msgtype": "m.image", "url": "mxc://example.org/cat", "filename": "cat.jpg",
             "info": {"mimetype": "image/jpeg", "w": 10, "h": 10, "thumbnail_url": "mxc://x/y"}}
    assert _post(act, "reply", {"uri": POST_URI, "content": {"body": "", "media": media}}).status_code == 200
    _, content, _ = act.synapse.sent[0]
    assert content["msgtype"] == "m.image" and content["url"] == "mxc://example.org/cat" and content["body"] == "cat.jpg"
    assert content["info"] == {"mimetype": "image/jpeg", "w": 10, "h": 10} and "formatted_body" not in content
    bad = {"msgtype": "m.file", "url": "mxc://example.org/doc"}
    assert _post(act, "reply", {"uri": POST_URI, "content": {"body": "x", "media": bad}}).status_code == 400


# Own posts: edit and delete.

OWN_POST = f"at://{OWN_DID}/app.bsky.feed.post/3kown"
OWN_REPLY = f"at://{OWN_DID}/app.bsky.feed.post/3kreply"


def _own_post_record(act, rkey, room_id, event_id):
    source = json.dumps({"kind": "matrix_post", "v": 6, "room_id": room_id, "event_id": event_id, "part": 0})
    base._run(act.env, act.env.repository.commit_repo(
        OWN_DID, rev="r", commit_cid="c", commit_block=b"", data_cid="d",
        upserts=[RecordRow(OWN_DID, "app.bsky.feed.post", rkey, "bafyown", source, event_id)], deletes=[],
    ))


@pytest.fixture
def own(act):
    """A post the user sent in their Profile Room, and a reply the bot
    carried for them in someone else's room."""
    add_account(act.env)
    act.synapse.events[(PROFILE_ROOM, "$mine")] = {
        "type": "m.room.message", "sender": USER, "event_id": "$mine", "content": {"msgtype": "m.text", "body": "first words"},
    }
    act.synapse.events[(REMOTE_ROOM, "$carried")] = {
        "type": "m.room.message", "sender": act.bot, "event_id": "$carried",
        "content": {"msgtype": "m.text", "body": "a reply", "com.beeper.per_message_profile": {"id": USER, "displayname": "Alice"},
                    "m.relates_to": {"rel_type": "m.thread", "event_id": POST_EVENT}},
    }
    _own_post_record(act, "3kown", PROFILE_ROOM, "$mine")
    _own_post_record(act, "3kreply", REMOTE_ROOM, "$carried")
    act.mirrored[OWN_POST] = PostRef(OWN_POST, "bafyown", PROFILE_ROOM, "$mine", USER, OWN_POST, "bafyown")
    act.mirrored[OWN_REPLY] = PostRef(OWN_REPLY, "bafyown", REMOTE_ROOM, "$carried", USER, POST_URI, "bafypost")
    act.synapse.redacted = []

    async def redact_event(room_id, event_id, *, as_user_id, reason=None):
        act.synapse.redacted.append((room_id, event_id, as_user_id))

    act.synapse.redact_event = redact_event
    return act


def test_mine_says_which_posts_are_the_users_own(own):
    _mirror(own)
    posts = _post(own, "mine", {"uris": [OWN_POST, OWN_REPLY, POST_URI]}).json()["posts"]
    assert posts[OWN_POST]["own"] == "user" and posts[OWN_POST]["editable"] is True
    # Bluesky has no edits, and the bridge carries none of a reply.
    assert posts[OWN_REPLY]["own"] == "bridge" and posts[OWN_REPLY]["editable"] is False
    assert "own" not in posts[POST_URI]
    # Not someone else's.
    assert "own" not in _post(own, "mine", {"uris": [OWN_POST]}, user=base.STRANGER).json()["posts"][OWN_POST]


def test_own_reads_the_post_as_it_stands(own):
    own.synapse.relations[(PROFILE_ROOM, "$mine")] = [
        {"sender": USER, "origin_server_ts": 2, "content": {"m.new_content": {"msgtype": "m.text", "body": "second words"}}},
        {"sender": "@else:example.org", "origin_server_ts": 3, "content": {"m.new_content": {"msgtype": "m.text", "body": "not theirs"}}},
    ]
    answer = _post(own, "own", {"uri": OWN_POST}).json()
    assert answer == {"room_id": PROFILE_ROOM, "event_id": "$mine", "by": "user", "body": "second words", "media": None, "editable": True}
    by_event = _post(own, "own", {"room_id": REMOTE_ROOM, "event_id": "$carried"}).json()
    assert by_event["by"] == "bridge" and by_event["editable"] is False and by_event["body"] == "a reply"
    assert _post(own, "own", {"room_id": PROFILE_ROOM, "event_id": "$carried"}).status_code == 404
    assert _post(own, "own", {"uri": POST_URI}).status_code == 404
    assert _post(own, "own", {"uri": OWN_POST}, user=base.STRANGER).status_code == 404


def test_a_bot_event_for_someone_else_is_not_the_users(own):
    own.synapse.events[(REMOTE_ROOM, "$carried")]["content"]["com.beeper.per_message_profile"] = {"id": base.STRANGER}
    assert _post(own, "own", {"uri": OWN_REPLY}).status_code == 404
    assert "own" not in _post(own, "mine", {"uris": [OWN_REPLY]}).json()["posts"][OWN_REPLY]


def test_deleting_a_carried_reply_deletes_it_on_bluesky_then_in_matrix(own):
    assert _post(own, "delete", {"uri": OWN_REPLY}).json() == {"ok": True}
    assert [r.rkey for r in _records(own, "app.bsky.feed.post")] == ["3kown"]
    assert own.synapse.redacted == [(REMOTE_ROOM, "$carried", own.bot)]


def test_what_the_user_sent_themselves_is_changed_in_matrix(own):
    refused = _post(own, "delete", {"uri": OWN_POST})
    assert refused.status_code == 409 and "in Matrix" in refused.json()["detail"]
    assert len(_records(own, "app.bsky.feed.post")) == 2 and own.synapse.redacted == []
    assert _post(own, "delete", {"uri": OWN_REPLY}, user=base.STRANGER).status_code == 404


def test_a_carried_reply_cant_be_edited(own):
    refused = _post(own, "edit", {"uri": OWN_REPLY, "content": {"body": "new"}})
    assert refused.status_code == 409 and "no edits" in refused.json()["detail"]
    assert own.synapse.sent == []


def test_page_has_the_own_post_menu(act):
    page = base._page_text(act.env.client)
    for marker in ("function ownMenu", "/widget/api/post/own", "/widget/api/post/delete", "editContent(", "You deleted this post."):
        assert marker in page
