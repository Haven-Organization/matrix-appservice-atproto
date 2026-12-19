"""bridge.global_profile_sync: a Profile Room's name, avatar and banner
following its owner's global Matrix profile, without fighting the other
bridges that may share the room.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest

from bridge import global_profile_sync as sync
from bridge.config import load_config
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
from bridge.repository import Account
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.synapse_client import SynapseError
from tests.test_bridge_settings import BASE_YAML

BOT = "@bluesky:example.org"
OWNER = "@alice:example.org"
OTHER = "@bob:example.org"
ROOM = "!profile:example.org"
DID = "did:plc:aaaaaaaaaaaaaaaaaaaaaaaa"


class FakeSynapse:
    """Room state with power levels the bot's sends are held to, and one
    global profile per user."""

    def __init__(self) -> None:
        self.state: dict[str, dict[tuple[str, str], dict]] = {}
        self.profiles: dict[str, dict] = {}
        self.sent: list[tuple[str, str, dict]] = []
        self.joined: list[str] = []
        self.left: list[str] = []
        self.created_rooms: list[dict] = []
        self.uploads: list[tuple[int, str]] = []

    def put(self, room_id, event_type, content, *, state_key="", sender=OWNER):
        self.state.setdefault(room_id, {})[(event_type, state_key)] = {"content": content, "sender": sender}

    def content(self, room_id, event_type, state_key=""):
        entry = self.state.get(room_id, {}).get((event_type, state_key))
        return None if entry is None else entry["content"]

    async def get_profile(self, user_id):
        if user_id not in self.profiles:
            raise SynapseError(404, "M_NOT_FOUND", "no profile")
        return dict(self.profiles[user_id])

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        return self.content(room_id, event_type, state_key)

    async def get_full_state(self, room_id, *, as_user_id):
        return [
            {"type": event_type, "state_key": state_key, "content": entry["content"], "sender": entry["sender"]}
            for (event_type, state_key), entry in self.state.get(room_id, {}).items()
        ]

    def _level(self, room_id, user_id, event_type) -> bool:
        levels = self.content(room_id, "m.room.power_levels")
        if levels is None:
            return True
        have = (levels.get("users") or {}).get(user_id, levels.get("users_default", 0))
        need = (levels.get("events") or {}).get(event_type, levels.get("state_default", 50))
        return have >= need

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        if not self._level(room_id, as_user_id, event_type):
            raise SynapseError(403, "M_FORBIDDEN", "not enough power")
        self.put(room_id, event_type, content, state_key=state_key, sender=as_user_id)
        self.sent.append((room_id, event_type, content))

    async def join_room(self, room_id, *, as_user_id, timeout=None):
        self.joined.append(room_id)
        self.put(room_id, "m.room.member", {"membership": "join"}, state_key=as_user_id, sender=as_user_id)

    async def leave_room(self, room_id, *, as_user_id):
        self.left.append(room_id)
        self.put(room_id, "m.room.member", {"membership": "leave"}, state_key=as_user_id, sender=as_user_id)

    async def get_joined_members(self, room_id, *, as_user_id):
        return [key for (event_type, key), entry in self.state.get(room_id, {}).items()
                if event_type == "m.room.member" and entry["content"].get("membership") == "join"]

    async def create_room(self, **kwargs):
        self.created_rooms.append(kwargs)
        room_id = f"!new{len(self.created_rooms)}:example.org"
        self.put(room_id, "m.room.create", {"room_version": "11"}, sender=BOT)
        self.put(room_id, "m.room.power_levels", {"users": {BOT: 100, **kwargs.get("power_level_users", {})}})
        self.put(room_id, "m.room.name", {"name": kwargs.get("name")}, sender=BOT)
        if kwargs.get("avatar_mxc"):
            self.put(room_id, "m.room.avatar", {"url": kwargs["avatar_mxc"]}, sender=BOT)
        if kwargs.get("topic"):
            self.put(room_id, "m.room.topic", {"topic": kwargs["topic"]}, sender=BOT)
        return room_id

    async def upload_media(self, data, content_type, filename, *, as_user_id):
        self.uploads.append((len(data), content_type))
        return "mxc://example.org/uploaded"

    async def invite_user(self, room_id, user_id, *, as_user_id, is_direct=False):
        pass

    async def is_server_admin(self, user_id):
        return False


def make_account(user=OWNER, *, did=DID, label="alice") -> Account:
    return Account(
        did=did, matrix_user_id=user, label=label, signing_key_hex="00" * 32, genesis_operation="{}",
        plc_registered=True, active=True, rev="", commit_cid="", commit_block=b"", data_cid="", created_at="2026-12-01",
    )


def shared_room(synapse: FakeSynapse, room_id: str = ROOM, *, owner_level: int = 100, bot_level: int = 50) -> None:
    """A room the owner made, which the bot is in with ``bot_level``."""
    synapse.put(room_id, "m.room.create", {"room_version": "11"})
    synapse.put(room_id, "m.room.power_levels", {"users": {OWNER: owner_level, BOT: bot_level}, "state_default": 50})
    synapse.put(room_id, "m.room.member", {"membership": "join"}, state_key=OWNER)
    synapse.put(room_id, "m.room.member", {"membership": "join"}, state_key=BOT, sender=BOT)


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML)
    config = load_config(path)
    repository = SqliteBridgeRepository(":memory:")
    synapse = FakeSynapse()
    app = SimpleNamespace(state=SimpleNamespace(
        config=config, repository=repository, synapse=synapse, background_tasks=set(),
    ))
    sleeps: list[float] = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(sync.asyncio, "sleep", no_sleep)
    return SimpleNamespace(app=app, synapse=synapse, repository=repository, sleeps=sleeps)


def run(coroutine):
    return asyncio.run(coroutine)


def linked(env, *, last=None, on=True):
    """The owner's Profile Room, already showing their profile, with sync on."""
    async def seed():
        if await env.repository.get_account(DID) is None:
            await env.repository.create_account(make_account())
            await env.repository.set_profile_room(DID, ROOM)
        state = {"on": on, "user": OWNER, **(last or {})}
        await env.repository.set_value(sync.KEY_PREFIX + ROOM, json.dumps(state))

    shared_room(env.synapse)
    env.synapse.put(ROOM, "m.room.name", {"name": "Alice"})
    env.synapse.put(ROOM, "m.room.avatar", {"url": "mxc://example.org/a1"})
    env.synapse.put(ROOM, PROFILE_BANNER_STATE_TYPE, {"url": "mxc://example.org/b1"})
    env.synapse.profiles[OWNER] = {
        "displayname": "Alice", "avatar_url": "mxc://example.org/a1", sync.GLOBAL_BANNER_FIELD: "mxc://example.org/b1",
    }
    run(seed())


APPLIED = {"display_name": "Alice", "avatar_mxc": "mxc://example.org/a1", "banner_mxc": "mxc://example.org/b1"}


def stored(env):
    return json.loads(run(env.repository.get_value(sync.KEY_PREFIX + ROOM)))


def member_event(*, before, after, user=OWNER):
    return {
        "type": "m.room.member", "room_id": ROOM, "state_key": user, "sender": user,
        "content": {"membership": "join", **after},
        "unsigned": {"prev_content": {"membership": "join", **before}},
    }


# never a no-op send


def test_a_room_already_up_to_date_gets_nothing_sent(env):
    linked(env)  # nothing recorded yet, so every field is compared
    applied = run(sync.sync_room(env.app, ROOM, delay=False, force=True))
    assert env.synapse.sent == []
    assert sorted(applied.done) == sorted(sync.SYNCED_FIELDS)
    assert {key: stored(env)[key] for key in APPLIED} == APPLIED


def test_a_per_room_nickname_with_the_same_global_profile_does_nothing(env):
    linked(env, last=APPLIED)
    event = member_event(before={"displayname": "Alice"}, after={"displayname": "Ally in here"})
    assert run(_with_tasks(env, event)) is True
    assert env.synapse.sent == []
    assert env.synapse.content(ROOM, "m.room.name") == {"name": "Alice"}


async def _with_tasks(env, event):
    """Run the trigger and the sync it starts in one event loop."""
    env.app.state.background_tasks = set()
    handled = await sync.maybe_handle_owner_profile_change(env.app, event)
    await asyncio.gather(*list(env.app.state.background_tasks))
    return handled


def test_other_member_events_are_not_triggers(env):
    linked(env, last=APPLIED)
    assert not run(sync.maybe_handle_owner_profile_change(env.app, member_event(before={}, after={}, user=OWNER)))
    assert env.app.state.background_tasks == set()
    assert not run(sync.maybe_handle_owner_profile_change(
        env.app, member_event(before={"displayname": "B"}, after={"displayname": "C"}, user=OTHER)
    ))
    joined = member_event(before={}, after={"displayname": "Alice"})
    joined["unsigned"]["prev_content"]["membership"] = "invite"
    assert not run(sync.maybe_handle_owner_profile_change(env.app, joined))


def test_sync_off_is_left_alone(env):
    linked(env, last=APPLIED, on=False)
    env.synapse.profiles[OWNER]["displayname"] = "Alice Two"
    assert not run(_with_tasks(env, member_event(before={"displayname": "Alice"}, after={"displayname": "Alice Two"})))
    assert run(sync.sync_room(env.app, ROOM, delay=False)) is None
    assert env.synapse.sent == []


# applying a global change


def test_a_global_name_change_waits_this_bridges_offset_then_sends_only_that(env):
    linked(env, last=APPLIED)
    env.synapse.profiles[OWNER]["displayname"] = "Alice Two"
    run(_with_tasks(env, member_event(before={"displayname": "Alice"}, after={"displayname": "Alice Two"})))
    assert env.sleeps == [sync.SYNC_DELAY_SECONDS] and sync.SYNC_DELAY_SECONDS == 15.0
    assert env.synapse.sent == [(ROOM, "m.room.name", {"name": "Alice Two"})]
    assert stored(env)["display_name"] == "Alice Two"


def test_a_sibling_bridge_that_applied_first_leaves_nothing_to_send(env, monkeypatch):
    linked(env, last=APPLIED)
    env.synapse.profiles[OWNER][sync.GLOBAL_BANNER_FIELD] = "mxc://example.org/b2"

    async def other_bridge_sends_meanwhile(seconds):
        env.synapse.put(ROOM, PROFILE_BANNER_STATE_TYPE, {"url": "mxc://example.org/b2"}, sender="@fediverse:example.org")

    monkeypatch.setattr(sync.asyncio, "sleep", other_bridge_sends_meanwhile)
    applied = run(sync.sync_room(env.app, ROOM, delay=True))
    assert env.synapse.sent == []
    assert applied.done == ["banner_mxc"] and applied.sent == []
    # Recorded as applied, so it isn't tried again.
    assert stored(env)["banner_mxc"] == "mxc://example.org/b2"
    assert run(sync.sync_room(env.app, ROOM, delay=False)) is None


def test_a_removed_global_avatar_removes_the_rooms(env):
    linked(env, last=APPLIED)
    del env.synapse.profiles[OWNER]["avatar_url"]
    run(sync.sync_room(env.app, ROOM, delay=False))
    assert env.synapse.sent == [(ROOM, "m.room.avatar", {})]
    assert stored(env)["avatar_mxc"] is None
    run(sync.sync_room(env.app, ROOM, delay=False, force=True))
    assert len(env.synapse.sent) == 1  # already removed: not sent again


def test_an_unreadable_global_profile_changes_nothing(env):
    linked(env, last=APPLIED)
    env.synapse.profiles.clear()
    assert run(sync.sync_room(env.app, ROOM, delay=False, force=True)) is None
    assert env.synapse.sent == []


def test_a_room_now_someone_elses_is_not_synced(env):
    linked(env, last=APPLIED)
    run(env.repository.set_value(sync.KEY_PREFIX + ROOM, json.dumps({"on": True, "user": OTHER})))
    env.synapse.profiles[OWNER]["displayname"] = "Changed"
    assert run(sync.sync_room(env.app, ROOM, delay=False)) is None
    assert env.synapse.sent == []


# whose power


def test_a_field_the_owner_may_not_set_is_skipped(env):
    linked(env, last=APPLIED)
    env.synapse.put(ROOM, "m.room.power_levels", {
        "users": {OWNER: 50, BOT: 100}, "state_default": 50, "events": {"m.room.avatar": 75},
    })
    env.synapse.profiles[OWNER].update(displayname="Alice Two", avatar_url="mxc://example.org/a2")
    applied = run(sync.sync_room(env.app, ROOM, delay=False))
    assert env.synapse.sent == [(ROOM, "m.room.name", {"name": "Alice Two"})]
    assert applied.not_permitted == ["avatar_mxc"]
    assert stored(env)["avatar_mxc"] == "mxc://example.org/a1"  # tried again later


def test_without_power_itself_the_bot_reports_what_it_needs(env):
    linked(env, last=APPLIED)
    env.synapse.put(ROOM, "m.room.power_levels", {"users": {OWNER: 100, BOT: 0}, "state_default": 50})
    env.synapse.profiles[OWNER]["displayname"] = "Alice Two"
    applied = run(sync.sync_room(env.app, ROOM, delay=False))
    assert applied.needs_power == ["m.room.name"] and env.synapse.sent == []
    assert stored(env)["display_name"] == "Alice"


def test_may_set_follows_power_levels_and_v12_creators():
    def state(levels=None, version="11", sender=OWNER, more=()):
        events = [{"type": "m.room.create", "state_key": "", "sender": sender,
                   "content": {"room_version": version, "additional_creators": list(more)}}]
        if levels is not None:
            events.append({"type": "m.room.power_levels", "state_key": "", "content": levels})
        return events

    levels = {"users": {OTHER: 50}, "state_default": 50, "events": {"m.room.name": 60}}
    assert sync.may_set(state(levels), OTHER, "m.room.topic")
    assert not sync.may_set(state(levels), OTHER, "m.room.name")
    assert not sync.may_set(state(levels), OWNER, "m.room.topic")  # a v11 creator is held to the levels
    assert sync.may_set(state(levels, version="12"), OWNER, "m.room.name")
    assert sync.may_set(state(levels, version="12", more=[OTHER]), OTHER, "m.room.name")
    assert sync.may_set(state(None), OTHER, "m.room.name")


# the poll


def test_the_poll_fires_at_this_bridges_offset_past_each_interval():
    period = 20 * 60.0
    assert sync.poll_slot(1200.0 + 14.9, period) == 0
    assert sync.poll_slot(1200.0 + 15.0, period) == 1
    assert sync.poll_slot(2400.0 + 14.0, period) == 1


def test_a_poll_pass_syncs_sync_on_rooms_and_survives_errors(env, monkeypatch):
    linked(env, last=APPLIED)
    run(env.repository.set_value(sync.KEY_PREFIX + "!broken:example.org", "{not json"))
    run(env.repository.set_value(sync.KEY_PREFIX + "!gone:example.org", json.dumps({"on": True, "user": OWNER})))
    env.synapse.profiles[OWNER][sync.GLOBAL_BANNER_FIELD] = "mxc://example.org/b2"
    run(sync.poll_once(env.app))
    assert env.synapse.sent == [(ROOM, PROFILE_BANNER_STATE_TYPE, {"url": "mxc://example.org/b2"})]
    assert env.sleeps == []  # the poll fires at the offset itself


def test_the_loop_polls_only_when_a_new_interval_begins(env, monkeypatch):
    times = iter([1000.0, 1000.0, 1300.0, 1300.0])
    passes = []

    async def fake_poll(app):
        passes.append(1)

    class Stop(Exception):
        pass

    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise Stop

    env.app.state.config = SimpleNamespace(bridge=SimpleNamespace(profile_sync_interval_minutes=5))
    monkeypatch.setattr(sync, "poll_once", fake_poll)
    monkeypatch.setattr(sync.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        run(sync.profile_sync_loop(env.app, clock=lambda: next(times)))
    assert passes == [1]  # not at startup, once the next interval (at 1215) began


# sibling bridges grant each other power

SIBLING = "@fediverse:example.org"
GHOST = "@fedi_carol:example.org"


def with_siblings(env):
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config,
        appservice=dataclasses.replace(
            config.appservice, other_bot_users=(SIBLING,), other_bridge_users=(r"@fedi_.*:example\\.org",)
        ),
    )


def join(user, *, inviter, room_id=ROOM, prev="invite", prev_sender=True):
    unsigned = {"prev_content": {"membership": prev}}
    if prev_sender:
        unsigned["prev_sender"] = inviter
    else:
        unsigned["replaces_state"] = "$invite"
    return {"type": "m.room.member", "room_id": room_id, "state_key": user, "sender": user,
            "content": {"membership": "join"}, "unsigned": unsigned}


def grant_room(env, *, bot_level=100, owner_level=100, sibling_level=0, events=None):
    linked(env, last=APPLIED)
    with_siblings(env)
    env.synapse.put(ROOM, "m.room.power_levels", {
        "users": {OWNER: owner_level, BOT: bot_level, SIBLING: sibling_level},
        "state_default": 50, "events": events or {"m.room.avatar": 60},
    })


def levels(env):
    return env.synapse.content(ROOM, "m.room.power_levels")["users"]


def test_a_sibling_bot_the_owner_invited_gets_the_power_to_set_the_profile(env):
    grant_room(env)
    assert run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER))) is True
    assert levels(env)[SIBLING] == 60  # the highest the profile's fields need
    assert levels(env)[OWNER] == 100 and levels(env)[BOT] == 100
    env.synapse.sent.clear()
    run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER)))
    assert env.synapse.sent == []  # already enough


def test_the_inviter_is_also_found_from_the_replaced_invite(env):
    grant_room(env)

    async def get_event(room_id, event_id, *, as_user_id):
        return {"sender": OWNER} if event_id == "$invite" else None

    env.synapse.get_event = get_event
    run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER, prev_sender=False)))
    assert levels(env)[SIBLING] == 60


def test_no_grant_for_a_ghost_a_stranger_invited_or_another_room(env):
    grant_room(env)
    assert not run(sync.maybe_grant_sibling_power(env.app, join(GHOST, inviter=OWNER)))
    assert not run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OTHER)))
    assert not run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER, prev="leave")))
    env.synapse.put("!other:example.org", "m.room.power_levels", {"users": {OWNER: 100, BOT: 100}})
    assert not run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER, room_id="!other:example.org")))
    assert env.synapse.sent == []


def test_a_grant_is_capped_by_this_bots_and_the_owners_level_and_never_lowers(env):
    grant_room(env, bot_level=55, events={"m.room.avatar": 90})
    run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER)))
    assert levels(env)[SIBLING] == 55
    env.synapse.sent.clear()
    grant_room(env, owner_level=40, events={"m.room.avatar": 90})
    run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER)))
    assert levels(env)[SIBLING] == 40
    env.synapse.sent.clear()
    grant_room(env, sibling_level=95, events={"m.room.avatar": 90})
    run(sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER)))
    assert levels(env)[SIBLING] == 95 and env.synapse.sent == []


# one grant between sibling bridges sharing the room

BOT2 = "@bluesky2:example.org"
CREATOR = "@zbot:example.org"
_real_sleep = asyncio.sleep


def shared_by_two(env, monkeypatch, *, extra_levels=None, bot2_member="join", v12_creator=None):
    """The Profile Room also run by a second bridge (bot BOT2), the sibling
    bot joined; returns that bridge's app."""
    monkeypatch.setattr(sync, "SIBLING_GRANT_FALLBACK_SECONDS", 0)
    env.released, env.senders = False, []

    async def held(seconds):
        # The fallback's wait: held until _settle, so it can't race the leader.
        env.sleeps.append(seconds)
        while not env.released:
            await _real_sleep(0)

    monkeypatch.setattr(sync.asyncio, "sleep", held)
    send = env.synapse.send_state_event

    async def recorded(room_id, event_type, content, *, as_user_id, state_key=""):
        await send(room_id, event_type, content, as_user_id=as_user_id, state_key=state_key)
        if event_type == "m.room.power_levels":
            env.senders.append(as_user_id)

    env.synapse.send_state_event = recorded
    grant_room(env, events={"m.room.avatar": 60})
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config, appservice=dataclasses.replace(config.appservice, other_bot_users=(SIBLING, BOT2, CREATOR)),
    )
    levels(env).update({BOT2: 100, **(extra_levels or {})})
    env.synapse.put(ROOM, "m.room.member", {"membership": "join"}, state_key=SIBLING, sender=SIBLING)
    if bot2_member:
        env.synapse.put(ROOM, "m.room.member", {"membership": bot2_member}, state_key=BOT2, sender=BOT2)
    if v12_creator:
        env.synapse.put(ROOM, "m.room.create", {"room_version": "12"}, sender=v12_creator)
        env.synapse.put(ROOM, "m.room.member", {"membership": "join"}, state_key=v12_creator, sender=v12_creator)
    repository = SqliteBridgeRepository(":memory:")

    async def seed():
        await repository.create_account(make_account())
        await repository.set_profile_room(DID, ROOM)

    run(seed())
    other = env.app.state.config
    return SimpleNamespace(state=SimpleNamespace(
        config=dataclasses.replace(other, appservice=dataclasses.replace(
            other.appservice, bot_localpart="bluesky2", other_bot_users=(SIBLING, BOT, CREATOR))),
        repository=repository, synapse=env.synapse, background_tasks=set(),
    ))


def power_sends(env):
    return list(env.senders)


async def _settle(env):
    env.released = True
    while sync._fallbacks:
        await asyncio.gather(*list(sync._fallbacks.values()))
        await _real_sleep(0)


def both_bridges_see_the_join(env, other_app):
    async def go():
        results = await asyncio.gather(
            sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER)),
            sync.maybe_grant_sibling_power(other_app, join(SIBLING, inviter=OWNER)),
        )
        immediate = len(power_sends(env))
        await _settle(env)
        return results, immediate

    return run(go())


def test_of_two_bridges_sharing_the_room_only_the_leader_grants(env, monkeypatch):
    other_app = shared_by_two(env, monkeypatch)
    env.synapse.sent.clear()
    results, immediate = both_bridges_see_the_join(env, other_app)
    assert results == [True, True]
    # Same level: the lower MXID ("@bluesky2" < "@bluesky:") leads; the other's fallback finds it done.
    assert immediate == 1 and len(power_sends(env)) == 1
    assert power_sends(env)[0] == BOT2 and levels(env)[SIBLING] == 60


def test_the_higher_level_leads(env, monkeypatch):
    other_app = shared_by_two(env, monkeypatch, extra_levels={BOT2: 90})
    env.synapse.sent.clear()
    both_bridges_see_the_join(env, other_app)
    assert len(power_sends(env)) == 1 and power_sends(env)[0] == BOT


def test_when_the_leader_does_nothing_the_fallback_grants_after_the_delay(env, monkeypatch):
    shared_by_two(env, monkeypatch)
    monkeypatch.setattr(sync, "SIBLING_GRANT_FALLBACK_SECONDS", 0.5)
    env.synapse.sent.clear()

    async def go():
        await sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER))
        await sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER))
        immediate, pending = len(power_sends(env)), len(sync._fallbacks)
        await _settle(env)
        return immediate, pending

    assert run(go()) == (0, 1)  # nothing at once, one fallback per (room, joiner)
    assert env.sleeps == [0.5]
    assert len(power_sends(env)) == 1 and power_sends(env)[0] == BOT and levels(env)[SIBLING] == 60


def test_a_sibling_bot_not_in_the_room_is_no_candidate(env, monkeypatch):
    shared_by_two(env, monkeypatch, bot2_member="invite")
    env.synapse.sent.clear()

    async def go():
        await sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER))
        return len(power_sends(env)), len(sync._fallbacks)

    assert run(go()) == (1, 0)
    assert env.sleeps == []


def test_a_room_v12_creator_leads_whatever_the_levels(env, monkeypatch):
    shared_by_two(env, monkeypatch, v12_creator=CREATOR)
    env.synapse.sent.clear()

    async def go():
        state = await env.synapse.get_full_state(ROOM, as_user_id=BOT)
        assert sync._grant_leader(state, [BOT, BOT2, CREATOR], SIBLING, OWNER) == CREATOR
        await sync.maybe_grant_sibling_power(env.app, join(SIBLING, inviter=OWNER))
        assert power_sends(env) == [] and len(sync._fallbacks) == 1
        levels(env)[SIBLING] = 60  # the creator's bridge grants meanwhile
        await _settle(env)

    run(go())
    assert power_sends(env) == []  # the fallback found it done


def test_a_joiner_with_enough_already_gets_nothing_from_anyone(env, monkeypatch):
    other_app = shared_by_two(env, monkeypatch, extra_levels={SIBLING: 60})
    env.synapse.sent.clear()
    both_bridges_see_the_join(env, other_app)
    assert power_sends(env) == [] and env.sleeps == []


def test_the_fallback_fits_in_the_joining_bridges_wait():
    assert sync.SIBLING_GRANT_FALLBACK_SECONDS + 2 * sync.SIBLING_GRANT_POLL_SECONDS < sync.SIBLING_GRANT_WAIT_SECONDS


def test_waiting_for_a_siblings_grant(env, monkeypatch):
    grant_room(env, bot_level=0, sibling_level=100)
    env.synapse.put(ROOM, "m.room.member", {"membership": "join"}, state_key=SIBLING, sender=SIBLING)
    polls = []

    async def sibling_grants_on_second_poll(seconds):
        polls.append(seconds)
        if len(polls) == 2:
            env.synapse.put(ROOM, "m.room.power_levels", {
                "users": {OWNER: 100, BOT: 60, SIBLING: 100}, "state_default": 50, "events": {"m.room.avatar": 60},
            })

    monkeypatch.setattr(sync.asyncio, "sleep", sibling_grants_on_second_poll)
    run(sync.wait_for_sibling_grant(env.app, ROOM, {"display_name": "New", "avatar_mxc": "mxc://example.org/new"}))
    assert polls == [2.0, 2.0]


def test_no_wait_without_a_sibling_able_to_grant_and_a_bounded_wait_with_one(env):
    grant_room(env, bot_level=0, sibling_level=10)
    env.synapse.put(ROOM, "m.room.member", {"membership": "join"}, state_key=SIBLING, sender=SIBLING)
    run(sync.wait_for_sibling_grant(env.app, ROOM, {"display_name": "New"}))
    assert env.sleeps == []  # the sibling can't grant 50
    grant_room(env, bot_level=0, sibling_level=100)
    env.synapse.put(ROOM, "m.room.member", {"membership": "leave"}, state_key=SIBLING, sender=SIBLING)
    run(sync.wait_for_sibling_grant(env.app, ROOM, {"display_name": "New"}))
    assert env.sleeps == []  # not joined
    env.synapse.put(ROOM, "m.room.member", {"membership": "join"}, state_key=SIBLING, sender=SIBLING)
    run(sync.wait_for_sibling_grant(env.app, ROOM, {"display_name": "New"}))
    assert sum(env.sleeps) == sync.SIBLING_GRANT_WAIT_SECONDS
    env.sleeps.clear()
    run(sync.wait_for_sibling_grant(env.app, ROOM, {"display_name": "Alice"}))
    assert env.sleeps == []  # already so: nothing to wait for
