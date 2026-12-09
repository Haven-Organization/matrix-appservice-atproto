"""Allowed posters of a Profile Room (bridge.posters): the ``]posters``
command, and their messages going out as the room's identity, driven
through the appservice's event dispatch with a real Pds.

Run with: python -m pytest tests
"""

from __future__ import annotations

import json

import pytest

from bridge import appservice_routes, edit_bridge
from bridge.posters import POSTERS_KEY, list_posters
from bridge.third_party import may_use_bridge
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, DAVE, FakeSynapse, run

# Its fixture, built on below.
env = test_identities.env

BOB = "@bob:example.org"
ERIN = "@erin:example.org"


class Synapse(FakeSynapse):
    """Also keeps the room messages the test sends, by event ID."""

    events: dict[str, dict]
    invited: list[tuple[str, str]]

    async def get_event(self, room_id, event_id, *, as_user_id):
        if event_id in self.events:
            return self.events[event_id]
        if event_id.startswith("$event"):
            return await super().get_event(room_id, event_id, as_user_id=as_user_id)
        return None

    async def get_joined_members(self, room_id, *, as_user_id):
        return [ALICE]

    async def invite_user(self, room_id, user_id, *, as_user_id=None):
        self.invited.append((room_id, user_id))


@pytest.fixture
def posters_env(env, monkeypatch):
    identities_env = env
    # The same stand-in (its ``say`` reads what it sent), with the above.
    synapse = identities_env.synapse
    synapse.__class__ = Synapse
    synapse.events, synapse.invited = {}, []

    async def no_interactions(request, rows):
        return ""

    # Edits ask the public AppView whether anyone interacted with the post.
    monkeypatch.setattr(edit_bridge, "_interactions", no_interactions)
    request = type("Request", (), {"app": identities_env.app})()
    counter = iter(range(1, 1000))

    def send(event_type, sender, room, content, **extra):
        event_id = f"$m{next(counter)}"
        event = {
            "type": event_type, "sender": sender, "room_id": room, "event_id": event_id,
            "origin_server_ts": 1764806400000, "content": content, **extra,
        }
        synapse.events[event_id] = event
        run(appservice_routes._handle_event(request, event))
        return event_id

    def post(sender, room, text, **content):
        return send("m.room.message", sender, room, {"msgtype": "m.text", "body": text, **content})

    def edit(sender, room, target, text):
        return post(
            sender, room, f"* {text}", **{
                "m.new_content": {"msgtype": "m.text", "body": text},
                "m.relates_to": {"rel_type": "m.replace", "event_id": target},
            }
        )

    def redact(sender, room, target):
        return send("m.room.redaction", sender, room, {"redacts": target})

    def react(sender, room, target, key):
        return send("m.reaction", sender, room, {"m.relates_to": {"rel_type": "m.annotation", "event_id": target, "key": key}})

    def records(event_id):
        return run(identities_env.repository.get_records_for_event(event_id))

    identities_env.say(ALICE, "]create profile")
    alice = run(identities_env.repository.get_account_for_user(ALICE))
    identities_env.__dict__.update(
        send=send, post=post, edit=edit, redact=redact, react=react, records=records, alice=alice,
        profile=alice.profile_room_id,
    )
    return identities_env


def test_listing_adding_and_removing(posters_env):
    env = posters_env
    room = env.profile
    assert "inside a Profile Room" in env.say(ALICE, "]posters")
    assert env.say(BOB, "]posters", room=room) == (
        'Only the owner (@alice:example.org) posts as alice.example.org from this room. '
        '"]posters add @user:example.org" lets someone else.'
    )
    # Anyone may look, even from another homeserver without a grant, but
    # only the owner or a bridge admin may change it.
    assert "Only the owner" in env.say(DAVE, "]posters list", room=room)
    assert "Only the owner of alice.example.org or a bridge admin" in env.say(BOB, f"]posters add {BOB}", room=room)
    assert "Usage: ]posters" in env.say(ALICE, "]posters add", room=room)
    assert "doesn't look like a valid MXID" in env.say(ALICE, "]posters add bob", room=room)
    assert "owns alice.example.org" in env.say(ALICE, f"]posters add {ALICE}", room=room)
    assert "is a bot or a bridged account" in env.say(ALICE, "]posters add @bluesky:example.org", room=room)
    ghost = f"@{env.config.appservice.user_prefix}someone:example.org"
    assert "is a bot or a bridged account" in env.say(ALICE, f"]posters add {ghost}", room=room)
    assert "Allowed @dave:matrix.org to post as alice.example.org" in env.say(ALICE, f"]posters add {DAVE}", room=room)
    assert (room, DAVE) in env.synapse.invited
    assert "may already post" in env.say(ALICE, f"]posters add {DAVE}", room=room)
    assert "Allowed @bob:example.org" in env.say(ADMIN, f"]posters add {BOB}", room=room)
    assert env.say(DAVE, "]posters", room=room) == (
        "Besides the owner (@alice:example.org), these may post as alice.example.org from this room:\n"
        "- @dave:matrix.org\n- @bob:example.org"
    )
    assert run(list_posters(env.repository, env.alice.did)) == [DAVE, BOB]
    assert "Only the owner" in env.say(BOB, f"]posters remove {DAVE}", room=room)
    assert "isn't allowed" in env.say(ALICE, f"]posters remove {ERIN}", room=room)
    assert "can no longer post as alice.example.org" in env.say(ALICE, f"]posters remove {DAVE}", room=room)
    assert run(list_posters(env.repository, env.alice.did)) == [BOB]
    env.say(ALICE, f"]posters remove {BOB}", room=room)
    assert run(env.repository.get_value(POSTERS_KEY.format(did=env.alice.did))) is None


def test_a_poster_posts_as_the_room_identity(posters_env):
    env = posters_env
    room = env.profile
    env.say(ALICE, f"]posters add {DAVE}", room=room)
    # Dave is on another homeserver with no grant of his own: he posts
    # as the room's identity all the same.
    assert not run(may_use_bridge(env.app, DAVE))
    posted = env.post(DAVE, room, "hello from a poster")
    rows = env.records(posted)
    assert [(row.did, row.collection) for row in rows] == [(env.alice.did, "app.bsky.feed.post")]
    # Someone not on the list stays Matrix-only.
    assert env.records(env.post(ERIN, room, "just chatting")) == []
    # Removing him stops it at once; what he published stays.
    env.say(ALICE, f"]posters remove {DAVE}", room=room)
    assert env.records(env.post(DAVE, room, "after removal")) == []
    assert env.records(posted) == rows


def test_a_poster_likes_and_replies_as_the_room_identity(posters_env):
    env = posters_env
    room = env.profile
    env.say(ALICE, f"]posters add {BOB}", room=room)
    own = env.post(ALICE, room, "a post of alice's")
    like = env.react(BOB, room, own, "\U0001F44D")
    assert [(row.did, row.collection) for row in env.records(like)] == [(env.alice.did, "app.bsky.feed.like")]
    reply = env.post(BOB, room, "a reply", **{"m.relates_to": {"m.in_reply_to": {"event_id": own}}})
    rows = env.records(reply)
    assert [row.did for row in rows] == [env.alice.did]
    assert json.loads(rows[0].source)["reply"]["parent"]["uri"].startswith(f"at://{env.alice.did}/")
    # Bob has no identity of his own, which a like outside the room needs.
    env.say(ALICE, f"]posters remove {BOB}", room=room)
    assert env.records(env.react(BOB, room, own, "\U0001F44D")) == []


def test_posters_edit_and_delete_only_their_own(posters_env):
    env = posters_env
    room = env.profile
    env.say(ALICE, f"]posters add {BOB}", room=room)
    env.say(ALICE, f"]posters add {DAVE}", room=room)
    bobs = env.post(BOB, room, "bob's post")
    daves = env.post(DAVE, room, "dave's post")
    alices = env.post(ALICE, room, "alice's post")

    def source_event(event_id):
        return json.loads(env.records(event_id)[0].source)["event_id"]

    # Bob's edit of his own post republishes it; his edit of Dave's, and
    # Alice's of Bob's, do nothing.
    edited = env.edit(BOB, room, bobs, "bob's post, edited")
    assert source_event(bobs) == edited
    env.edit(BOB, room, daves, "not bob's to edit")
    assert source_event(daves) == daves
    env.edit(ALICE, room, bobs, "not alice's to edit either")
    assert source_event(bobs) == edited
    # Bob may delete only his own; the owner may delete anyone's.
    env.redact(BOB, room, daves)
    env.redact(BOB, room, alices)
    assert env.records(daves) and env.records(alices)
    env.redact(BOB, room, bobs)
    assert env.records(bobs) == []
    env.redact(ALICE, room, daves)
    assert env.records(daves) == []


def test_republish_by_a_poster(posters_env):
    env = posters_env
    room = env.profile
    env.say(ALICE, f"]posters add {BOB}", room=room)
    bobs = env.post(BOB, room, "bob's post")
    alices = env.post(ALICE, room, "alice's post")
    before = {row.rkey for row in env.records(bobs)}
    assert env.say(BOB, "]republish", room=room, reply_to=bobs) == "Republished."
    assert {row.rkey for row in env.records(bobs)} != before
    # Not someone else's: that falls back to his own (missing) identity.
    assert "You need a Bluesky identity first" in env.say(BOB, "]republish", room=room, reply_to=alices)


def test_posters_are_parked_with_their_owner(posters_env):
    env = posters_env
    env.say(ADMIN, f"]allow mxid {DAVE}")
    env.say(DAVE, "]create profile")
    dave = run(env.repository.get_account_for_user(DAVE))
    room = dave.profile_room_id
    env.say(DAVE, f"]posters add {BOB}", room=room)
    assert [row.did for row in env.records(env.post(BOB, room, "while dave may"))] == [dave.did]
    env.say(ADMIN, f"]disallow mxid {DAVE}")
    assert env.records(env.post(BOB, room, "while dave may not")) == []


def test_deleting_the_identity_drops_its_posters(posters_env):
    env = posters_env
    env.say(ALICE, f"]posters add {BOB}", room=env.profile)
    run(env.repository.delete_account(env.alice.did))
    assert run(env.repository.get_value(POSTERS_KEY.format(did=env.alice.did))) is None


def test_an_admin_ban_beats_the_owners_permission():
    from types import SimpleNamespace

    from bridge.posters import is_poster

    class Repo:
        def __init__(self, banned):
            self.banned = banned

        async def get_value(self, key):
            return json.dumps([BOB])

        async def list_third_party_allows(self):
            return [SimpleNamespace(rule_type="mxid", value=BOB, tier="banned")] if self.banned else []

    account = SimpleNamespace(did="did:plc:x", matrix_user_id=ALICE)
    config = SimpleNamespace(synapse=SimpleNamespace(server_name="example.org"),
                             bridge=SimpleNamespace(additional_domains=()))
    assert run(is_poster(Repo(False), account, BOB, config=config))
    assert not run(is_poster(Repo(True), account, BOB, config=config))
