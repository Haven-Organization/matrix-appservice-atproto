"""The rooms the bridge makes for one user alone are run by that user's
domain bot (bridge.domain_bots.bot_for_user) when they have one: their
Profile Room (made or adopted), space and the bot's seat in their chats.
Users without one keep the primary bot. Against the stand-in homeserver
of tests.test_domain_bot_invites, behind the real SynapseClient.

Run with: python -m pytest tests
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from bridge import domain_bots, global_profile_sync, inviting, new_profile, profile_rooms, spaces
from bridge.msc4501 import SOCIAL_PROFILE_USER_ID_STATE_TYPE
from tests.test_domain_bot_invites import (
    ALICE,
    CAROL,
    DAVE,
    DOMAIN_BOT,
    PRIMARY_BOT,
    build_env,
    grant,
    run,
)

SIBLING = "@nostr:example.com"
PRIMARY_SIBLING = "@nostr:example.org"


@pytest.fixture
def env(tmp_path):
    return build_env(tmp_path)


def in_room(env, room_id, since=0):
    """(acting user, token) of every request about ``room_id``."""
    return {
        call[2:] for call in env.homeserver.calls[since:]
        if call[1].startswith(f"/_matrix/client/v3/rooms/{room_id}/") or call[1].endswith(f"/join/{room_id}")
    }


def creates(env, since=0):
    return [
        (user, token, body) for (method, path, user, token), body in zip(env.homeserver.calls[since:], env.homeserver.bodies[since:])
        if path.endswith("/createRoom")
    ]


def quiet_profile_rooms(monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    async def bind(app, account, room_id):
        await profile_rooms.mark_profile_owner(app, room_id, account.matrix_user_id)
        return account

    monkeypatch.setattr(profile_rooms, "add_bridge_widget", nothing)
    monkeypatch.setattr(profile_rooms, "bind_profile_room", bind)


# Which bot


def test_bot_for_user(env):
    bot = lambda user: run(domain_bots.bot_for_user(env.app, user))  # noqa: E731
    assert bot(CAROL) == DOMAIN_BOT
    assert bot(ALICE) == PRIMARY_BOT
    assert bot("@erin:example.net") == PRIMARY_BOT  # a domain without a bot
    assert bot(DAVE) == PRIMARY_BOT  # no grant
    grant(env, DAVE, domain="example.com")
    assert bot(DAVE) == DOMAIN_BOT
    assert run(new_profile.link_bot(env.app, CAROL)) == DOMAIN_BOT
    assert run(new_profile.link_bot(env.app, ALICE)) == PRIMARY_BOT


def test_acting_bot(env):
    assert domain_bots.acting_bot(env.app, "!x:example.org") == PRIMARY_BOT
    run(domain_bots.record_room(env.app, "!x:example.org", DOMAIN_BOT))
    assert domain_bots.acting_bot(env.app, "!x:example.org") == DOMAIN_BOT


def test_sibling_bots_beside_the_link_bot():
    config = SimpleNamespace(appservice=SimpleNamespace(
        other_bot_users=(PRIMARY_SIBLING, SIBLING, "@fediverse:example.org"),
    ))
    # Of each bridge, its bot on the link bot's server name when listed, else what is listed.
    assert global_profile_sync.sibling_bots_beside(config, DOMAIN_BOT) == [SIBLING, "@fediverse:example.org"]
    assert global_profile_sync.sibling_bots_beside(config, PRIMARY_BOT) == [PRIMARY_SIBLING, "@fediverse:example.org"]


# A new Profile Room


def test_a_domain_users_profile_room_is_its_bots(env, monkeypatch):
    quiet_profile_rooms(monkeypatch)
    account = run(profile_rooms.create_profile_room(env.app, SimpleNamespace(did="did:plc:carol", matrix_user_id=CAROL), name="Carol"))
    ((user, token, body),) = creates(env)
    assert (user, token) == (DOMAIN_BOT, "as-domain")
    assert body["invite"] == [CAROL]
    room_id = next(iter(env.homeserver.rooms))
    assert domain_bots.room_bot(env.app, room_id) == DOMAIN_BOT
    assert run(env.repository.get_value(domain_bots.ROOM_KEY_PREFIX + room_id)) == DOMAIN_BOT
    # Marked as hers, as the domain bot: the primary bot never acts there.
    assert env.homeserver.state(room_id, SOCIAL_PROFILE_USER_ID_STATE_TYPE)["sender"] == DOMAIN_BOT
    assert in_room(env, room_id) == {(DOMAIN_BOT, "as-domain")}
    assert env.homeserver.levels(room_id)["users"] == {DOMAIN_BOT: 100, CAROL: 99}
    assert account.matrix_user_id == CAROL


def test_a_primary_users_profile_room_stays_the_primary_bots(env, monkeypatch):
    quiet_profile_rooms(monkeypatch)
    run(profile_rooms.create_profile_room(env.app, SimpleNamespace(did="did:plc:alice", matrix_user_id=ALICE), name="Alice"))
    ((user, token, body),) = creates(env)
    assert (user, token) == (PRIMARY_BOT, "as-secret") and body["invite"] == [ALICE]
    room_id = next(iter(env.homeserver.rooms))
    assert domain_bots.room_bot(env.app, room_id) is None


def test_a_granted_third_party_on_the_domain_gets_its_bot(env, monkeypatch):
    quiet_profile_rooms(monkeypatch)
    grant(env, DAVE, domain="example.com")
    run(profile_rooms.create_profile_room(env.app, SimpleNamespace(did="did:plc:dave", matrix_user_id=DAVE), name="Dave"))
    ((user, token, body),) = creates(env)
    assert (user, token) == (DOMAIN_BOT, "as-domain") and body["invite"] == [DAVE]


def test_the_invite_level_of_a_domain_bots_profile_room_is_kept_in_line(env):
    hs = env.homeserver
    room = hs.add_room(DOMAIN_BOT, users={CAROL: 99}, members=(CAROL,), invite=0)
    run(domain_bots.record_room(env.app, room, DOMAIN_BOT))

    adopted = hs.add_room(CAROL, users={DOMAIN_BOT: 100}, members=(DOMAIN_BOT,), invite=0)
    run(domain_bots.record_room(env.app, adopted, DOMAIN_BOT))

    async def profile_room(room_id):
        return SimpleNamespace(matrix_user_id=CAROL) if room_id in (room, adopted) else None

    env.repository.get_account_for_profile_room = profile_room
    assert run(inviting.resync_invite_level(env.app, room))
    assert hs.levels(room)["invite"] == 10
    ((user, token, _body),) = hs.requests("PUT", "/state/m.room.power_levels")
    assert (user, token) == (DOMAIN_BOT, "as-domain")
    # One the user made and the domain bot adopted: left alone.
    assert not run(inviting.resync_invite_level(env.app, adopted))
    assert hs.levels(adopted)["invite"] == 0


# The space


def test_a_domain_users_space_is_its_bots(env):
    space = run(spaces.ensure_user_space(env.app, CAROL))
    ((user, token, body),) = creates(env)
    assert (user, token) == (DOMAIN_BOT, "as-domain") and body["invite"] == [CAROL]
    assert domain_bots.room_bot(env.app, space) == DOMAIN_BOT
    # A Remote User Room filed in it: the child as the domain bot, the
    # parent pointer as the primary bot that runs that room.
    remote = env.homeserver.add_room(PRIMARY_BOT)
    run(spaces.add_room_to_space(env.app, CAROL, remote))
    assert env.homeserver.state(space, "m.space.child", remote)["sender"] == DOMAIN_BOT
    assert env.homeserver.state(remote, "m.space.parent", space)["sender"] == PRIMARY_BOT
    # Alice's is the primary bot's.
    alices = run(spaces.ensure_user_space(env.app, ALICE))
    assert creates(env)[-1][:2] == (PRIMARY_BOT, "as-secret")
    assert domain_bots.room_bot(env.app, alices) is None


def test_replacing_a_primary_bot_space_moves_it_to_the_domain_bot(env):
    hs = env.homeserver
    old = hs.add_room(PRIMARY_BOT, users={CAROL: 99}, members=(CAROL,))
    run(env.repository.set_user_space(CAROL, old))
    child = hs.add_room(PRIMARY_BOT)
    hs.set_state(old, "m.space.child", {"via": ["example.org"], "order": "0"}, PRIMARY_BOT, child)
    new = run(spaces.replace_user_space(env.app, CAROL))
    ((user, token, body),) = creates(env)
    assert (user, token) == (DOMAIN_BOT, "as-domain") and body["invite"] == [CAROL]
    assert domain_bots.room_bot(env.app, new) == DOMAIN_BOT
    assert hs.state(new, "m.space.child", child)["sender"] == DOMAIN_BOT
    # The old one is retired by the primary bot, which runs it.
    assert hs.state(old, "m.room.tombstone")["sender"] == PRIMARY_BOT
    assert domain_bots.room_bot(env.app, old) is None


# Adopting a room


def adoptable(env, *, primary_joined=False):
    hs = env.homeserver
    room = hs.add_room(CAROL, users={DOMAIN_BOT: 100, PRIMARY_BOT: 100}, members=(PRIMARY_BOT,) if primary_joined else ())
    hs.set_state(room, SOCIAL_PROFILE_USER_ID_STATE_TYPE, {"user_id": CAROL}, CAROL)
    hs.set_member(room, DOMAIN_BOT, "invite")
    return room


def adopt_env(env, monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    async def bind(app, account, room_id):
        return account

    class Pds:
        async def create_account(self, user, *, label=None):
            return SimpleNamespace(did="did:plc:carol", matrix_user_id=user, label=label, profile_room_id=None)

        def handle_of(self, account):
            return "carol.example.com"

    env.app.state.pds = Pds()
    monkeypatch.setattr(new_profile, "bind_profile_room", bind)
    monkeypatch.setattr(new_profile, "_finish_setup", nothing)


def adopt(env, room):
    wanted = new_profile.NewProfile(
        custom_id="", room_id=room, sync=False, display_name="Carol", bio=None, avatar_mxc=None, banner_mxc=None,
        dry_run=False,
    )
    return run(new_profile._adopt(env.request, CAROL, wanted, "carol"))


def test_an_adopted_room_is_run_by_the_users_domain_bot(env, monkeypatch):
    adopt_env(env, monkeypatch)
    room = adoptable(env)
    answer = adopt(env, room)
    assert answer["ok"], answer
    hs = env.homeserver
    assert hs.membership(room, DOMAIN_BOT) == "join" and hs.membership(room, PRIMARY_BOT) is None
    assert domain_bots.room_bot(env.app, room) == DOMAIN_BOT
    # Only asked whether the primary bot is in it; everything else as the domain bot.
    probe = ("GET", f"/_matrix/client/v3/rooms/{room}/state/m.room.member/{PRIMARY_BOT}", PRIMARY_BOT, "as-secret")
    assert {call for call in hs.calls if call[2] == PRIMARY_BOT and room in call[1]} == {probe}
    assert in_room(env, room) - {probe[2:]} == {(DOMAIN_BOT, "as-domain")}
    assert hs.state(room, "m.room.name")["sender"] == DOMAIN_BOT
    ((user, token, notice),) = hs.requests("PUT", f"/rooms/{room}/send/")
    assert (user, token) == (DOMAIN_BOT, "as-domain") and "Profile Room of @carol.example.com" in notice["body"]


def test_a_room_the_primary_bot_is_in_is_adopted_by_it(env, monkeypatch):
    adopt_env(env, monkeypatch)
    room = adoptable(env, primary_joined=True)
    answer = adopt(env, room)
    assert answer["ok"], answer
    assert domain_bots.room_bot(env.app, room) is None
    assert env.homeserver.membership(room, DOMAIN_BOT) == "invite"  # never joined


def test_a_refused_room_is_left_and_forgotten(env, monkeypatch):
    adopt_env(env, monkeypatch)
    room = adoptable(env)
    env.homeserver.set_state(room, SOCIAL_PROFILE_USER_ID_STATE_TYPE, {"user_id": ALICE}, CAROL)
    answer = adopt(env, room)
    assert not answer["ok"] and "marked" in answer["message"]
    assert ("POST", f"/_matrix/client/v3/rooms/{room}/leave", DOMAIN_BOT, "as-domain") in env.homeserver.calls
    assert domain_bots.room_bot(env.app, room) is None
    assert run(env.repository.get_value(domain_bots.ROOM_KEY_PREFIX + room)) is None


# Sibling bridges in a domain bot's Profile Room


def test_a_sibling_is_raised_by_the_domain_bot(env):
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config, appservice=dataclasses.replace(config.appservice, other_bot_users=(SIBLING,)),
    )
    hs = env.homeserver
    room = hs.add_room(DOMAIN_BOT, users={CAROL: 99}, members=(CAROL, SIBLING))
    run(domain_bots.record_room(env.app, room, DOMAIN_BOT))

    async def profile_room(room_id):
        return SimpleNamespace(matrix_user_id=CAROL) if room_id == room else None

    env.repository.get_account_for_profile_room = profile_room
    event = {
        "type": "m.room.member", "room_id": room, "state_key": SIBLING, "content": {"membership": "join"},
        "unsigned": {"prev_content": {"membership": "invite"}, "prev_sender": CAROL},
    }
    assert run(global_profile_sync.maybe_grant_sibling_power(env.app, event))
    assert hs.levels(room)["users"][SIBLING] == 50
    ((user, token, _body),) = hs.requests("PUT", "/state/m.room.power_levels")
    assert (user, token) == (DOMAIN_BOT, "as-domain")
