"""Posts a Profile Room's owner made in another network's app, shown in
the room by a sibling bridge's bot with the software.haven.posted_elsewhere
marker (bridge.posted_elsewhere), driven through the appservice's event
dispatch with a real Pds.

Run with: python -m pytest tests
"""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest

from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD, POSTED_ELSEWHERE_FIELD
from bridge.posted_elsewhere import posted_elsewhere_by
from bridge.posters import list_posters
from tests import test_posters
from tests.test_identities import ALICE, DAVE, run
from tests.test_posters import BOB, ERIN

# The fixtures built on below.
env = test_posters.env
posters_env = test_posters.posters_env

NOSTR_BOT = "@nostr:example.org"
FEDI_BOT = "@fediverse:example.org"
NOSTR_GHOST = "@nostr_npub1abc:example.org"


def marker(owner=ALICE, network="nostr"):
    return {
        POSTED_ELSEWHERE_FIELD: {"user_id": owner, "network": network},
        PER_MESSAGE_PROFILE_FIELD: {"id": owner, "displayname": "Alice"},
    }


@pytest.fixture
def elsewhere_env(posters_env):
    env = posters_env
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config,
        appservice=dataclasses.replace(
            config.appservice,
            other_bot_users=(NOSTR_BOT, FEDI_BOT),
            other_bridge_users=(r"@nostr_.*:example\.org", r"@nostr.*:example\.org"),
        ),
    )

    def marked(sender, room, text, *, owner=ALICE, **content):
        return env.post(sender, room, text, **{**marker(owner), **content})

    def published(event_id):
        return [(row.did, row.collection) for row in env.records(event_id)]

    env.__dict__.update(marked=marked, published=published)
    return env


def test_a_sibling_bots_marked_post_is_the_owners(elsewhere_env):
    env = elsewhere_env
    posted = env.marked(NOSTR_BOT, env.profile, "gm from a nostr app")
    assert env.published(posted) == [(env.alice.did, "app.bsky.feed.post")]
    # Any listed sibling bot, for any network.
    other = env.marked(FEDI_BOT, env.profile, "hello from a fediverse app")
    assert env.published(other) == [(env.alice.did, "app.bsky.feed.post")]
    # Delivered twice: published once.
    before = env.records(posted)
    from bridge import appservice_routes

    event = env.synapse.events[posted]
    run(appservice_routes._handle_event(type("R", (), {"app": env.app})(), event))
    assert env.records(posted) == before


def test_a_marked_reply_is_the_owners_reply(elsewhere_env):
    env = elsewhere_env
    room = env.profile
    own = env.post(ALICE, room, "a post of alice's")
    reply = env.marked(NOSTR_BOT, room, "a reply from a nostr app", **{"m.relates_to": {
        "rel_type": "m.thread", "event_id": own, "is_falling_back": False, "m.in_reply_to": {"event_id": own},
    }})
    rows = env.records(reply)
    assert [row.did for row in rows] == [env.alice.did]
    parent = env.records(own)[0]
    assert json.loads(rows[0].source)["reply"]["parent"]["uri"] == f"at://{env.alice.did}/{parent.collection}/{parent.rkey}"


@pytest.mark.parametrize("sender", [
    ERIN,  # an ordinary local user in the room
    DAVE,  # a user of another homeserver
    BOB,
    NOSTR_GHOST,  # a sibling bridge's ghost: matches its pattern, not the bot list
    "@nostrbot:example.org",  # matches a pattern only
    "@nostr:example.org.evil.example.com",  # a prefix of a listed bot
    "@Nostr:example.org",  # not the exact MXID
    "@bluesky:example.org",  # this bridge's own bot
    "@at_someone:example.org",  # this bridge's own ghost
])
def test_nobody_else_gets_anything_from_the_marker(elsewhere_env, sender):
    env = elsewhere_env
    assert env.published(env.marked(sender, env.profile, "pretending to be alice")) == []


def test_a_listed_bot_counts_only_for_this_bridges_own_bot_list(elsewhere_env):
    env = elsewhere_env
    # Even if misconfigured to list this bridge's own bot, it is never trusted.
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(config, appservice=dataclasses.replace(
        config.appservice, other_bot_users=("@bluesky:example.org", NOSTR_BOT)))
    assert env.published(env.marked("@bluesky:example.org", env.profile, "own bot")) == []


@pytest.mark.parametrize("content", [
    marker(owner=BOB),  # names someone else
    {**marker(), PER_MESSAGE_PROFILE_FIELD: {"id": BOB}},  # marker and profile disagree
    {**marker(), POSTED_ELSEWHERE_FIELD: {"user_id": BOB}},
    {POSTED_ELSEWHERE_FIELD: {"user_id": ALICE, "network": "nostr"}},  # no per-message profile
    {**marker(), PER_MESSAGE_PROFILE_FIELD: ALICE},  # profile not a dict
    {**marker(), POSTED_ELSEWHERE_FIELD: ALICE},  # marker not a dict
    {**marker(), POSTED_ELSEWHERE_FIELD: True},
    {**marker(), POSTED_ELSEWHERE_FIELD: {"user_id": [ALICE]}},  # user_id not a string
    {**marker(), POSTED_ELSEWHERE_FIELD: {"network": "nostr"}},
])
def test_a_bad_marker_publishes_nothing(elsewhere_env, content):
    env = elsewhere_env
    assert env.published(env.post(NOSTR_BOT, env.profile, "not quite", **content)) == []


def test_only_in_the_owners_profile_room(elsewhere_env):
    env = elsewhere_env
    env.say(BOB, "]create profile")
    bob = run(env.repository.get_account_for_user(BOB))
    # Alice's post shown in Bob's Profile Room, and in a room that's no
    # Profile Room at all (a Remote User Room, say).
    assert env.published(env.marked(NOSTR_BOT, bob.profile_room_id, "in bob's room")) == []
    assert env.published(env.marked(NOSTR_BOT, "!ghost:example.org", "in a ghost room")) == []
    # Bob's own post in his room is his.
    assert env.published(env.marked(NOSTR_BOT, bob.profile_room_id, "bob's", owner=BOB)) == [
        (bob.did, "app.bsky.feed.post")
    ]


def test_setting_off(elsewhere_env):
    env = elsewhere_env
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, posts_from_other_apps=False))
    assert env.published(env.marked(NOSTR_BOT, env.profile, "while off")) == []
    own = env.post(ALICE, env.profile, "alice's own")
    reply = env.marked(NOSTR_BOT, env.profile, "reply while off", **{"m.relates_to": {
        "rel_type": "m.thread", "event_id": own, "m.in_reply_to": {"event_id": own}}})
    assert env.published(reply) == []


def test_an_edit_with_the_marker_changes_nothing(elsewhere_env):
    env = elsewhere_env
    room = env.profile
    posted = env.marked(NOSTR_BOT, room, "original")
    source = json.loads(env.records(posted)[0].source)["event_id"]
    edit = env.marked(NOSTR_BOT, room, "* edited", **{
        "m.new_content": {"msgtype": "m.text", "body": "edited"},
        "m.relates_to": {"rel_type": "m.replace", "event_id": posted},
    })
    assert env.published(edit) == []
    assert json.loads(env.records(posted)[0].source)["event_id"] == source
    # An edit of the owner's own post, by the bot with the marker, isn't hers either.
    alices = env.post(ALICE, room, "alice's")
    env.marked(NOSTR_BOT, room, "* hijacked", **{
        "m.new_content": {"msgtype": "m.text", "body": "hijacked"},
        "m.relates_to": {"rel_type": "m.replace", "event_id": alices},
    })
    assert json.loads(env.records(alices)[0].source)["event_id"] == alices


def test_a_marked_command_never_runs_as_the_owner(elsewhere_env):
    env = elsewhere_env
    room = env.profile
    before = len(env.synapse.sent)
    for text in (f"]posters add {ERIN}", "]delete profile", "]help"):
        assert env.published(env.marked(NOSTR_BOT, room, text)) == []
    assert run(list_posters(env.repository, env.alice.did)) == []
    assert run(env.repository.get_account_for_user(ALICE)) is not None
    assert env.synapse.sent[before:] == []  # not even answered


def test_an_unmarked_sibling_bot_message_is_still_ignored(elsewhere_env):
    env = elsewhere_env
    # A per-message profile alone (as on reactions and other things the
    # Nostr bot shows for the owner) is no sign of a post.
    content = {PER_MESSAGE_PROFILE_FIELD: {"id": ALICE, "displayname": "Alice"}}
    assert env.published(env.post(NOSTR_BOT, env.profile, "group chat line", **content)) == []
    assert env.published(env.post(NOSTR_BOT, env.profile, "a plain bot notice")) == []


# The helper on its own.


def _config(*, on=True, bots=(NOSTR_BOT,)):
    return SimpleNamespace(
        bridge=SimpleNamespace(posts_from_other_apps=on, additional_domains=()),
        appservice=SimpleNamespace(
            other_bot_users=bots, other_bridge_users=(r"@nostr_.*:example\.org",),
            bot_localpart="bluesky", user_prefix="at_",
        ),
        synapse=SimpleNamespace(server_name="example.org"),
    )


def _event(sender=NOSTR_BOT, content=None, event_type="m.room.message"):
    return {
        "type": event_type, "sender": sender, "room_id": "!profile:example.org", "event_id": "$e",
        "content": {"msgtype": "m.text", "body": "hi", **(marker() if content is None else content)},
    }


def test_helper_accepts_only_the_exact_case():
    config = _config()
    assert posted_elsewhere_by(config, _event(), ALICE)
    assert not posted_elsewhere_by(_config(on=False), _event(), ALICE)
    assert not posted_elsewhere_by(_config(bots=()), _event(), ALICE)  # an empty list trusts nobody
    assert not posted_elsewhere_by(config, _event(), BOB)  # not the room's owner
    assert not posted_elsewhere_by(config, _event(), "")
    assert not posted_elsewhere_by(config, _event(sender=NOSTR_GHOST), ALICE)
    assert not posted_elsewhere_by(config, _event(sender=ALICE), ALICE)
    assert not posted_elsewhere_by(config, _event(event_type="m.reaction"), ALICE)
    assert not posted_elsewhere_by(config, _event(content={}), ALICE)
    assert not posted_elsewhere_by(config, {**_event(), "content": "nope"}, ALICE)
    assert not posted_elsewhere_by(config, _event(content={**marker(), "m.new_content": {"body": "x"}}), ALICE)
    assert not posted_elsewhere_by(
        config, _event(content={**marker(), "m.relates_to": {"rel_type": "m.replace", "event_id": "$x"}}), ALICE)
    assert not posted_elsewhere_by(_config(bots=("@bluesky:example.org",)), _event(sender="@bluesky:example.org"), ALICE)
    # A reply (a thread message) is fine.
    assert posted_elsewhere_by(
        config, _event(content={**marker(), "m.relates_to": {"rel_type": "m.thread", "event_id": "$x"}}), ALICE)
