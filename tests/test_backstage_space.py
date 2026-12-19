"""bridge.backstage_space: ghosts join bridge rooms through one hidden space
instead of an invite per room, falling back to the invite whenever that
doesn't work.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace

import pytest

import adhoc_backfill_backstage_space as backfill
import bridge.remote_accounts as remote_accounts
from bridge import backstage_space
from bridge.post_mirroring import _ensure_ghost_in_room
from bridge.repository import RemoteAccount
from bridge.synapse_client import SynapseError

SERVER = "example.org"
BOT = "@bluesky:example.org"
GHOST = "@bsky_aliceaaaaaaaaaaaaaaaaaaa:example.org"
OTHER_GHOST = "@bsky_bobbbbbbbbbbbbbbbbbbbbbb:example.org"
LOCAL = "@carol:example.org"
OTHER_SPACE = "!community:example.org"


class FakeSynapse:
    """Just enough of a homeserver to enforce join rules."""

    def __init__(self) -> None:
        self.rooms: dict[str, dict] = {}
        self.account_data: dict[tuple[str, str], dict] = {}
        self.no_power: set[str] = set()
        self.created: list[dict] = []
        self.invites_sent: list[tuple[str, str]] = []
        self.state_writes: list[tuple[str, dict]] = []
        self.slow_rooms: set[str] = set()
        self.join_timeouts: list[tuple[str, float | None]] = []
        self._ids = itertools.count(1)

    def add_room(self, join_rule: str, *, allow: list[dict] | None = None, members=(BOT,)) -> str:
        room_id = f"!room{next(self._ids)}:{SERVER}"
        content = {"join_rule": join_rule}
        if allow:
            content["allow"] = allow
        self.rooms[room_id] = {"join_rules": content, "members": set(members), "invited": set()}
        return room_id

    async def create_room(self, *, as_user_id, invite=None, join_rule=None, join_rule_allow=None, room_type=None, **kwargs):
        room_id = self.add_room(join_rule or "invite", allow=join_rule_allow, members=(as_user_id,))
        self.rooms[room_id]["invited"].update(invite or [])
        self.created.append(
            {"room_id": room_id, "invite": invite, "join_rule": join_rule, "allow": join_rule_allow, "room_type": room_type}
        )
        return room_id

    async def get_account_data(self, user_id, event_type):
        return self.account_data.get((user_id, event_type))

    async def set_account_data(self, user_id, event_type, content):
        self.account_data[(user_id, event_type)] = content

    async def get_joined_members(self, room_id, *, as_user_id):
        return sorted(self.rooms[room_id]["members"])

    async def invite_user(self, room_id, user_id, *, as_user_id, is_direct=False):
        if user_id in self.rooms[room_id]["members"]:
            raise SynapseError(403, "M_FORBIDDEN", "already in the room")
        self.rooms[room_id]["invited"].add(user_id)
        self.invites_sent.append((room_id, user_id))

    async def join_room(self, room_id, *, as_user_id, timeout=None):
        self.join_timeouts.append((room_id, timeout))
        if room_id in self.slow_rooms:
            import httpx

            raise httpx.ReadTimeout("slow")
        room = self.rooms[room_id]
        rules = room["join_rules"]
        allowed = (
            as_user_id in room["members"]
            or as_user_id in room["invited"]
            or rules["join_rule"] == "public"
            or (
                rules["join_rule"] in ("restricted", "knock_restricted")
                and any(as_user_id in self.rooms.get(c["room_id"], {}).get("members", ()) for c in rules.get("allow", []))
            )
        )
        if not allowed:
            raise SynapseError(403, "M_FORBIDDEN", "not allowed to join")
        room["invited"].discard(as_user_id)
        room["members"].add(as_user_id)

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        assert event_type == "m.room.join_rules"
        return dict(self.rooms[room_id]["join_rules"])

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        assert event_type == "m.room.join_rules"
        if room_id in self.no_power:
            raise SynapseError(403, "M_FORBIDDEN", "insufficient power")
        self.rooms[room_id]["join_rules"] = dict(content)
        self.state_writes.append((room_id, dict(content)))

    async def aclose(self):
        pass


def _app(synapse: FakeSynapse, *, enabled: bool = True) -> SimpleNamespace:
    config = SimpleNamespace(
        bridge=SimpleNamespace(
            backstage_space_enabled=enabled,
            space_avatar_mxc=None,
            ghost_room_join_rule="knock",
            world_readable_remote_rooms=False,
        ),
        appservice=SimpleNamespace(bot_localpart="bluesky", bot_avatar_mxc="mxc://example.org/bot", user_prefix="bsky_"),
        synapse=SimpleNamespace(server_name=SERVER),
    )
    return SimpleNamespace(state=SimpleNamespace(config=config, synapse=synapse))


def _space(synapse: FakeSynapse) -> str:
    return synapse.account_data[(BOT, backstage_space.ACCOUNT_DATA_TYPE)]["room_id"]


def run(coro):
    return asyncio.run(coro)


def test_off_by_default_nothing_happens() -> None:
    synapse = FakeSynapse()
    app = _app(synapse, enabled=False)
    room = synapse.add_room("knock")
    assert run(backstage_space.ensure_ghost_access(app, room_id=room, ghost=GHOST)) is False
    assert synapse.created == [] and synapse.state_writes == []
    assert run(backstage_space.creation_join_rule(app, "knock")) == ("knock", None)


def test_the_space_is_created_once_and_kept_in_account_data() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    first = run(backstage_space.ensure_backstage_space(app))
    assert synapse.created[0]["room_type"] == "m.space"
    assert run(backstage_space.ensure_backstage_space(app)) == first
    fresh = _app(synapse)  # a restart: found again through account data
    assert run(backstage_space.ensure_backstage_space(fresh)) == first
    assert len(synapse.created) == 1


@pytest.mark.parametrize(("rule", "expected"), [("knock", "knock_restricted"), ("invite", "restricted")])
def test_rooms_are_converted_to_the_restricted_form(rule, expected) -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    room = synapse.add_room(rule)
    assert run(backstage_space.maybe_upgrade_join_rule(app, room)) is True
    assert synapse.rooms[room]["join_rules"] == {
        "join_rule": expected,
        "allow": [{"type": "m.room_membership", "room_id": _space(synapse)}],
    }


def test_an_existing_restriction_is_kept_and_not_repeated() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    theirs = {"type": "m.room_membership", "room_id": OTHER_SPACE}
    room = synapse.add_room("restricted", allow=[theirs])
    assert run(backstage_space.maybe_upgrade_join_rule(app, room)) is True
    allow = synapse.rooms[room]["join_rules"]["allow"]
    assert allow[0] == theirs and allow[1]["room_id"] == _space(synapse)
    writes = len(synapse.state_writes)
    assert run(backstage_space.maybe_upgrade_join_rule(app, room)) is True
    assert len(synapse.state_writes) == writes


def test_public_rooms_and_rooms_without_power_are_left_alone() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    public = synapse.add_room("public")
    locked = synapse.add_room("knock")
    synapse.no_power.add(locked)
    assert run(backstage_space.maybe_upgrade_join_rule(app, public)) is False
    assert run(backstage_space.maybe_upgrade_join_rule(app, locked)) is False
    assert synapse.rooms[public]["join_rules"] == {"join_rule": "public"}
    assert synapse.rooms[locked]["join_rules"] == {"join_rule": "knock"}


def test_a_ghost_gets_in_lazily_without_a_room_invite() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    room = synapse.add_room("knock")
    assert run(backstage_space.ensure_ghost_access(app, room_id=room, ghost=GHOST)) is True
    assert GHOST in synapse.rooms[room]["members"]
    assert GHOST in synapse.rooms[_space(synapse)]["members"]
    assert (room, GHOST) not in synapse.invites_sent
    # A second ghost into another converted room: only its one space join.
    other = synapse.add_room("knock")
    run(backstage_space.maybe_upgrade_join_rule(app, other))
    run(backstage_space.join_ghost_to_backstage_space(app, OTHER_GHOST))
    sent = len(synapse.invites_sent)
    assert run(backstage_space.ensure_ghost_access(app, room_id=other, ghost=OTHER_GHOST)) is True
    assert len(synapse.invites_sent) == sent


def test_post_mirroring_falls_back_to_the_invite() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    locked = synapse.add_room("knock")
    synapse.no_power.add(locked)
    assert run(_ensure_ghost_in_room(app, GHOST, locked)) is True
    assert (locked, GHOST) in synapse.invites_sent and GHOST in synapse.rooms[locked]["members"]
    open_room = synapse.add_room("knock")
    assert run(_ensure_ghost_in_room(app, OTHER_GHOST, open_room)) is True
    assert (open_room, OTHER_GHOST) not in synapse.invites_sent


@pytest.fixture
def quiet_room_setup(monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    for name in ("_mark_profile_room", "_apply_banner", "send_bridge_info"):
        monkeypatch.setattr(remote_accounts, name, nothing)


def _create(app) -> str:
    identity = SimpleNamespace(did="did:plc:alice", handle="alice.example.org")
    return run(
        remote_accounts.create_remote_room(
            app, identity, GHOST, label="Alice", description=None, avatar_mxc=None, profile={}
        )
    )


def test_new_remote_rooms_skip_the_ghost_invite(quiet_room_setup) -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    room = _create(app)
    made = synapse.created[-1]
    assert made["invite"] is None and made["join_rule"] == "knock_restricted"
    assert made["allow"] == [{"type": "m.room_membership", "room_id": _space(synapse)}]
    assert GHOST in synapse.rooms[room]["members"]
    assert (room, GHOST) not in synapse.invites_sent


def test_new_remote_rooms_unchanged_when_off(quiet_room_setup) -> None:
    synapse = FakeSynapse()
    app = _app(synapse, enabled=False)
    room = _create(app)
    made = synapse.created[-1]
    assert made["invite"] == [GHOST] and made["join_rule"] == "knock" and made["allow"] is None
    assert GHOST in synapse.rooms[room]["members"]


def test_backfill_finds_remote_and_profile_rooms_and_their_ghosts() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    remote_room = synapse.add_room("knock", members=(BOT, GHOST))
    profile_room = synapse.add_room("knock", members=(BOT, LOCAL, OTHER_GHOST))
    repository = SimpleNamespace()

    async def list_remote_accounts():
        return [RemoteAccount("did:plc:alice", "alice.example.org", "https://pds.example.org", GHOST, remote_room)]

    async def list_accounts():
        return [SimpleNamespace(matrix_user_id=LOCAL, profile_room_id=profile_room), SimpleNamespace(matrix_user_id="@x:example.org", profile_room_id=None)]

    repository.list_remote_accounts = list_remote_accounts
    repository.list_accounts = list_accounts
    rooms = run(backfill._in_scope_rooms(repository))
    assert set(rooms) == {remote_room, profile_room}
    by_room, ghosts = run(backfill._ghosts_by_room(app, rooms, BOT))
    assert by_room == {remote_room: [GHOST], profile_room: [OTHER_GHOST]}
    assert ghosts == {GHOST, OTHER_GHOST}


def test_the_settings_pass_keeps_the_backstage_restriction() -> None:
    """Startup convergence of the configured join rule mustn't undo the
    backstage space: knock_restricted is knock, restricted is invite."""
    synapse = FakeSynapse()
    app = _app(synapse)
    other = {"type": "m.room_membership", "room_id": OTHER_SPACE}
    kept = synapse.add_room("knock_restricted", allow=[other])
    run(remote_accounts._converge_join_rule(app, kept, "knock"))
    assert synapse.state_writes == []
    # A real change of setting keeps the allow list in the new rule's restricted form.
    run(remote_accounts._converge_join_rule(app, kept, "invite"))
    assert synapse.rooms[kept]["join_rules"] == {"join_rule": "restricted", "allow": [other]}
    run(remote_accounts._converge_join_rule(app, kept, "public"))
    assert synapse.rooms[kept]["join_rules"] == {"join_rule": "public"}
    plain = synapse.add_room("invite")
    run(remote_accounts._converge_join_rule(app, plain, "knock"))
    assert synapse.rooms[plain]["join_rules"] == {"join_rule": "knock"}


def test_an_upgrade_keeps_a_leftover_allow_list() -> None:
    synapse = FakeSynapse()
    app = _app(synapse)
    other = {"type": "m.room_membership", "room_id": OTHER_SPACE}
    room = synapse.add_room("knock", allow=[other])
    assert run(backstage_space.maybe_upgrade_join_rule(app, room)) is True
    rules = synapse.rooms[room]["join_rules"]
    assert rules["join_rule"] == "knock_restricted" and rules["allow"][0] == other and len(rules["allow"]) == 2


def test_a_slow_space_join_falls_back_to_an_invite() -> None:
    """Joining a big space can outlast an ordinary request's timeout: it is
    given longer, and if it still times out the ghost is invited instead of
    the timeout escaping. A slow room join is logged, not raised."""
    synapse = FakeSynapse()
    app = _app(synapse)
    space = run(backstage_space.ensure_backstage_space(app))
    synapse.slow_rooms.add(space)
    assert run(backstage_space.join_ghost_to_backstage_space(app, GHOST)) is False
    assert (space, backstage_space.SPACE_JOIN_TIMEOUT) in synapse.join_timeouts
    room = synapse.add_room("knock")
    assert run(_ensure_ghost_in_room(app, GHOST, room)) is True
    assert (room, GHOST) in synapse.invites_sent
    slow = synapse.add_room("knock")
    synapse.slow_rooms.add(slow)
    assert run(_ensure_ghost_in_room(app, OTHER_GHOST, slow)) is False
