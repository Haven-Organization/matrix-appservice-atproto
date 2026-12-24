"""bridge.inviting: an additional domain's bot invites its own users into
the bridge's rooms (joining them as a helper only), and the invite power
level settings of Profile Rooms and Remote User Rooms. Against a stand-in
homeserver that keeps room state, behind the real SynapseClient.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from bridge import backstage_space, bridge_settings, chat, domain_bots, inviting, profile_rooms, remote_accounts
from bridge.appservice_routes import maybe_accept_invite
from bridge.atproto.identity import RemoteIdentity
from bridge.config import ConfigError
from bridge.domains import build_handle_domains, refresh_grant_domains
from bridge.follows import invite_to_room
from bridge.membership import maybe_handle_knock, maybe_handle_leave
from bridge.repository import RemoteAccount
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.synapse_client import SynapseClient
from tests.test_bridge_settings import BASE_YAML
from tests.test_domain_bots import DOMAINS

PRIMARY_BOT = "@bluesky:example.org"
DOMAIN_BOT = "@bluesky:example.com"
GHOST = "@at_ghostaaaaaaaaaaaaaaaaaaaa:example.org"
CAROL = "@carol:example.com"  # a user of the additional domain (same homeserver)
ALICE = "@alice:example.org"
DAVE = "@dave:matrix.org"
FRANK = "@frank:matrix.org"
SPACE = "!backstage:example.org"


def run(coroutine):
    return asyncio.run(coroutine)


class Homeserver:
    """Rooms with real state (create, power levels, join rules, members)."""

    def __init__(self, room_version: str = "10") -> None:
        self.room_version = room_version
        self.rooms: dict[str, list[dict]] = {}
        # Who may join a room without an invite (a restricted join rule).
        self.open_to: dict[str, set[str]] = {}
        self.refuse_invites_from: set[str] = set()
        self.account_data: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str, str | None, str]] = []
        self.bodies: list[dict] = []
        self._ids = itertools.count(1)

    # Room state helpers

    def add_room(self, creator: str, *, users: dict[str, int] | None = None, members=(), invite: int | None = 0,
                 version: str | None = None, room_id: str | None = None) -> str:
        room_id = room_id or f"!r{next(self._ids)}:example.org"
        version = version or self.room_version
        levels: dict = {"users": dict(users or {}), "users_default": 0, "state_default": 50, "events_default": 0}
        if version not in ("12",):
            levels["users"].setdefault(creator, 100)
        if invite is not None:
            levels["invite"] = invite
        self.rooms[room_id] = [
            {"type": "m.room.create", "state_key": "", "sender": creator, "content": {"room_version": version}},
            {"type": "m.room.power_levels", "state_key": "", "sender": creator, "content": levels},
        ]
        for member in (creator, *members):
            self.set_member(room_id, member, "join")
        return room_id

    def state(self, room_id: str, event_type: str, state_key: str = "") -> dict | None:
        for event in self.rooms[room_id]:
            if event["type"] == event_type and event["state_key"] == state_key:
                return event
        return None

    def set_state(self, room_id: str, event_type: str, content: dict, sender: str, state_key: str = "") -> None:
        existing = self.state(room_id, event_type, state_key)
        if existing is not None:
            self.rooms[room_id].remove(existing)
        self.rooms[room_id].append({"type": event_type, "state_key": state_key, "sender": sender, "content": content})

    def set_member(self, room_id: str, user: str, membership: str) -> None:
        self.set_state(room_id, "m.room.member", {"membership": membership}, user, user)

    def membership(self, room_id: str, user: str) -> str | None:
        return ((self.state(room_id, "m.room.member", user) or {}).get("content") or {}).get("membership")

    def levels(self, room_id: str) -> dict:
        return self.state(room_id, "m.room.power_levels")["content"]

    def requests(self, method: str, fragment: str) -> list[tuple[str | None, str, dict]]:
        return [
            (user, token, body)
            for (m, path, user, token), body in zip(self.calls, self.bodies)
            if m == method and fragment in path
        ]

    # The API

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        user = request.url.params.get("user_id")
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, user, token))
        self.bodies.append(json.loads(json.dumps(body)))
        if path.endswith("/capabilities"):
            return httpx.Response(200, json={"capabilities": {"m.room_versions": {"default": self.room_version}}})
        if "/account_data/" in path:
            key = (path.split("/user/")[1].split("/")[0], path.rsplit("/", 1)[1])
            if request.method == "PUT":
                self.account_data[key] = body
                return httpx.Response(200, json={})
            if key in self.account_data:
                return httpx.Response(200, json=self.account_data[key])
            return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
        if path.endswith("/createRoom"):
            override = body.get("power_level_content_override") or {}
            room_id = self.add_room(user, users=override.get("users"), invite=override.get("invite", 0))
            self.levels(room_id).update({k: v for k, v in override.items() if k != "users"})
            for invitee in body.get("invite") or []:
                self.set_member(room_id, invitee, "invite")
            return httpx.Response(200, json={"room_id": room_id})
        if "/join/" in path:
            room_id = path.split("/join/")[1]
            if room_id not in self.rooms:
                return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
            if self.membership(room_id, user) in ("join", "invite") or user in self.open_to.get(room_id, set()):
                self.set_member(room_id, user, "join")
                return httpx.Response(200, json={"room_id": room_id})
            return httpx.Response(403, json={"errcode": "M_FORBIDDEN", "error": "not invited"})
        if "/rooms/" not in path:
            return httpx.Response(200, json={})
        room_id = path.split("/rooms/")[1].split("/")[0]
        if room_id not in self.rooms:
            return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
        if path.endswith("/invite"):
            if user in self.refuse_invites_from:
                return httpx.Response(403, json={"errcode": "M_FORBIDDEN", "error": "no power"})
            if self.membership(room_id, body["user_id"]) == "join":
                return httpx.Response(403, json={"errcode": "M_FORBIDDEN", "error": "already in the room"})
            self.set_member(room_id, body["user_id"], "invite")
            return httpx.Response(200, json={})
        if path.endswith("/joined_members"):
            joined = [e["state_key"] for e in self.rooms[room_id] if e["type"] == "m.room.member"
                      and e["content"].get("membership") == "join"]
            return httpx.Response(200, json={"joined": {m: {} for m in joined}})
        if path.endswith("/state") and request.method == "GET":
            return httpx.Response(200, json=self.rooms[room_id])
        if "/state/" in path:
            event_type, _, state_key = path.split("/state/")[1].partition("/")
            if request.method == "PUT":
                self.set_state(room_id, event_type, body, user, state_key)
                return httpx.Response(200, json={"event_id": f"$s{len(self.calls)}"})
            event = self.state(room_id, event_type, state_key)
            if event is None:
                return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
            return httpx.Response(200, json=event["content"])
        if "/send/" in path:
            return httpx.Response(200, json={"event_id": f"$e{len(self.calls)}"})
        return httpx.Response(200, json={})


def make_config(tmp_path, extra: str = ""):
    from bridge.config import load_config

    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML.replace("  admin_token: operator-secret", "  admin_token: operator-secret" + DOMAINS + extra))
    return load_config(path)


def build_env(tmp_path, *, room_version: str = "10", extra: str = ""):
    config = make_config(tmp_path, extra)
    homeserver = Homeserver(room_version)
    synapse = SynapseClient("http://hs.invalid", as_token="as-secret")
    synapse._client = httpx.AsyncClient(base_url="http://hs.invalid", transport=httpx.MockTransport(homeserver.handler))
    repository = SqliteBridgeRepository(":memory:")
    app = FastAPI()
    app.state.config = config
    app.state.repository = repository
    app.state.synapse = synapse
    app.state.handle_policy = build_handle_domains(config)
    app.state.background_tasks = set()
    run(domain_bots.load(app))
    return SimpleNamespace(app=app, config=config, synapse=synapse, homeserver=homeserver, repository=repository,
                           request=SimpleNamespace(app=app))


@pytest.fixture
def env(tmp_path):
    return build_env(tmp_path)


def grant(env, user, *, domain=None, rule_type="mxid", tier="full"):
    run(env.repository.add_third_party_allow(rule_type, user, tier, granted_by=ALICE, now="2026-01-01T00:00:00Z",
                                             domain=domain))
    run(refresh_grant_domains(env.app))


def set_bridge(env, **changes):
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, **changes))


# Who invites


def test_inviter_rule(env):
    inviter = lambda default, invitee: run(inviting.inviter_for(env.app, default, invitee))  # noqa: E731
    # A user of the additional domain: its bot, for the primary bot and for a ghost.
    assert inviter(PRIMARY_BOT, CAROL) == DOMAIN_BOT
    assert inviter(GHOST, CAROL) == DOMAIN_BOT
    # The default inviter is already on their server name.
    assert inviter(DOMAIN_BOT, CAROL) == DOMAIN_BOT
    # A user of the primary server name.
    assert inviter(PRIMARY_BOT, ALICE) == PRIMARY_BOT
    # A third party: ungranted, granted on the primary domain, granted on the additional one.
    assert inviter(PRIMARY_BOT, DAVE) == PRIMARY_BOT
    grant(env, DAVE)
    assert inviter(PRIMARY_BOT, DAVE) == PRIMARY_BOT
    grant(env, DAVE, domain="example.com")
    assert inviter(GHOST, DAVE) == DOMAIN_BOT
    # Banned, though their homeserver's grant names the domain.
    grant(env, "matrix.org", rule_type="homeserver", domain="example.com")
    assert inviter(PRIMARY_BOT, "@gina:matrix.org") == DOMAIN_BOT
    grant(env, FRANK, tier="banned")
    assert inviter(PRIMARY_BOT, FRANK) == PRIMARY_BOT
    # A domain without a bot.
    assert inviter(PRIMARY_BOT, "@erin:example.net") == PRIMARY_BOT


# Letting the domain bot invite


def test_joins_through_the_backstage_space_and_is_raised_to_the_invite_level(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={ALICE: 99}, members=(ALICE,), invite=10)
    hs.open_to[room] = {DOMAIN_BOT}
    assert run(inviting.ensure_bot_can_invite(env.app, room, DOMAIN_BOT, PRIMARY_BOT))
    assert hs.requests("POST", "/invite") == []  # no invite needed
    assert hs.membership(room, DOMAIN_BOT) == "join"
    assert hs.levels(room)["users"] == {PRIMARY_BOT: 100, ALICE: 99, DOMAIN_BOT: 10}
    (sent,) = hs.requests("PUT", "/state/m.room.power_levels")
    assert sent[:2] == (PRIMARY_BOT, "as-secret")
    # Again: nothing more to do.
    assert run(inviting.ensure_bot_can_invite(env.app, room, DOMAIN_BOT, PRIMARY_BOT))
    assert len(hs.requests("PUT", "/state/m.room.power_levels")) == 1


def test_invited_by_the_helper_when_it_cant_join(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={GHOST: 100}, members=(GHOST,), invite=0)
    assert run(inviting.ensure_bot_can_invite(env.app, room, DOMAIN_BOT, GHOST))
    ((user, token, body),) = hs.requests("POST", "/invite")
    assert (user, token, body["user_id"]) == (GHOST, "as-secret", DOMAIN_BOT)
    assert hs.membership(room, DOMAIN_BOT) == "join"
    assert hs.requests("PUT", "/state/m.room.power_levels") == []  # invite level 0: enough already
    # Only ever a helper: the room isn't recorded as the domain bot's.
    assert domain_bots.room_bot(env.app, room) is None


def test_v12_creators_stay_out_of_the_users_list(tmp_path):
    env = build_env(tmp_path, room_version="12")
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={ALICE: 99}, members=(ALICE,), invite=10, version="12")
    hs.open_to[room] = {DOMAIN_BOT}
    assert run(inviting.ensure_bot_can_invite(env.app, room, DOMAIN_BOT, PRIMARY_BOT))
    assert hs.levels(room)["users"] == {ALICE: 99, DOMAIN_BOT: 10}


def test_failure_falls_back_to_the_old_inviter(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, members=(), invite=0)
    hs.refuse_invites_from.add(GHOST)  # the helper can't let the domain bot in
    hs.set_member(room, GHOST, "join")
    run(inviting.invite_into_bridge_room(env.app, room, CAROL, PRIMARY_BOT, helper=GHOST))
    assert hs.membership(room, CAROL) == "invite"
    assert [call[:2] for call in hs.requests("POST", "/invite") if call[2]["user_id"] == CAROL] == [(PRIMARY_BOT, "as-secret")]
    # Nobody may raise the domain bot: the old inviter too.
    other = hs.add_room(PRIMARY_BOT, users={PRIMARY_BOT: 5}, invite=10)
    hs.open_to[other] = {DOMAIN_BOT}
    assert not run(inviting.ensure_bot_can_invite(env.app, other, DOMAIN_BOT, PRIMARY_BOT))


def test_a_room_another_homeserver_made_keeps_the_old_inviter(env):
    hs = env.homeserver
    room = hs.add_room(DAVE, members=(PRIMARY_BOT,), users={PRIMARY_BOT: 100}, invite=0)
    hs.open_to[room] = {DOMAIN_BOT}
    run(inviting.invite_into_bridge_room(env.app, room, CAROL, PRIMARY_BOT))
    assert hs.membership(room, DOMAIN_BOT) is None
    assert [call[0] for call in hs.requests("POST", "/invite")] == [PRIMARY_BOT]


def test_follow_invite_and_knocks_go_through_the_domain_bot(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={GHOST: 100}, members=(GHOST,), invite=10)
    run(env.repository.save_remote_account(RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", GHOST, room)))
    run(invite_to_room(env.app, room, CAROL))
    assert hs.membership(room, CAROL) == "invite"
    assert [c[:2] for c in hs.requests("POST", "/invite") if c[2]["user_id"] == CAROL] == [(DOMAIN_BOT, "as-domain")]
    assert hs.levels(room)["users"][DOMAIN_BOT] == 10
    # A knock on the Remote User Room: the ghost lets the domain bot in, which invites.
    knock = {"type": "m.room.member", "room_id": room, "state_key": "@zed:example.com", "content": {"membership": "knock"}}
    assert run(maybe_handle_knock(env.request, knock))
    assert [c[:2] for c in hs.requests("POST", "/invite") if c[2]["user_id"] == "@zed:example.com"] == [(DOMAIN_BOT, "as-domain")]
    # Alice, of the primary server name, is invited by the ghost as before.
    assert run(maybe_handle_knock(env.request, {**knock, "state_key": ALICE}))
    assert [c[0] for c in hs.requests("POST", "/invite") if c[2]["user_id"] == ALICE] == [GHOST]
    assert domain_bots.room_bot(env.app, room) is None


def test_chat_rooms_keep_the_ghost_as_inviter(env, monkeypatch):
    async def fake_ensure_ghost(app, identity):
        return GHOST, "Ghost", None, None, {}

    monkeypatch.setattr(chat, "ensure_ghost", fake_ensure_ghost)
    account = SimpleNamespace(did="did:plc:carol", matrix_user_id=CAROL)
    identity = RemoteIdentity("did:plc:ghost", "g.example.net", "https://pds")
    room = run(chat.ensure_chat_room(env.app, account, identity, "convo"))
    hs = env.homeserver
    create = next(body for (m, p, user, _t), body in zip(hs.calls, hs.bodies) if p.endswith("/createRoom") and user == GHOST)
    # The ghost invites the user; the bot in the room is the user's domain bot.
    assert create["invite"] == [CAROL, DOMAIN_BOT]
    assert hs.membership(room, DOMAIN_BOT) == "join" and hs.membership(room, PRIMARY_BOT) is None
    assert domain_bots.room_bot(env.app, room) == DOMAIN_BOT
    assert hs.requests("POST", "/invite") == []
    # A user of the primary server name: the primary bot, as before.
    alice = SimpleNamespace(did="did:plc:alice", matrix_user_id=ALICE)
    other = run(chat.ensure_chat_room(env.app, alice, identity, "convo2"))
    create = [body for (m, p, user, _t), body in zip(hs.calls, hs.bodies) if p.endswith("/createRoom") and user == GHOST][-1]
    assert create["invite"] == [ALICE, PRIMARY_BOT]
    assert hs.membership(other, PRIMARY_BOT) == "join" and domain_bots.room_bot(env.app, other) is None


# The domain bot's invites from the bridge


def invite_event(room_id, sender):
    return {"type": "m.room.member", "state_key": DOMAIN_BOT, "sender": sender, "room_id": room_id,
            "event_id": "$invite", "content": {"membership": "invite"}}


@pytest.mark.parametrize("sender", [PRIMARY_BOT, GHOST])
def test_invites_from_the_bridge_are_accepted_silently(env, sender):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={GHOST: 100}, members=(GHOST,))
    hs.set_member(room, DOMAIN_BOT, "join")  # joined already, by ensure_bot_can_invite
    assert run(maybe_accept_invite(env.request, invite_event(room, sender)))
    assert hs.membership(room, DOMAIN_BOT) == "join"
    assert hs.requests("POST", "/leave") == []
    assert hs.requests("PUT", "/send/") == []  # no welcome
    assert domain_bots.room_bot(env.app, room) is None
    assert run(env.repository.get_value(f"domain_bot_room:{room}")) is None
    # Removed from it again: nothing is cleaned up or unfollowed.
    run(env.repository.save_remote_account(RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", GHOST, room)))
    left = {"type": "m.room.member", "state_key": DOMAIN_BOT, "room_id": room, "content": {"membership": "leave"}}
    assert not run(maybe_handle_leave(env.request, left))


@pytest.mark.parametrize("sender", [PRIMARY_BOT, GHOST])
def test_invites_from_the_bridge_never_record_the_room(env, sender):
    hs = env.homeserver
    room = hs.add_room(GHOST, invite=None)  # the primary bot isn't in it
    hs.set_member(room, DOMAIN_BOT, "invite")
    assert run(maybe_accept_invite(env.request, invite_event(room, sender)))
    assert hs.membership(room, DOMAIN_BOT) == "join"
    assert domain_bots.room_bot(env.app, room) is None
    assert run(env.repository.get_value(f"domain_bot_room:{room}")) is None


def test_a_person_inviting_it_where_it_already_helps_doesnt_make_it_leave(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, members=(CAROL, DOMAIN_BOT))
    assert run(maybe_accept_invite(env.request, invite_event(room, CAROL)))
    assert hs.requests("POST", "/leave") == []


# The backstage space


def test_domain_bots_join_the_backstage_space(tmp_path):
    env = build_env(tmp_path, extra="\n  backstage_space_enabled: true")
    hs = env.homeserver
    hs.add_room(PRIMARY_BOT, room_id=SPACE)
    hs.account_data[(PRIMARY_BOT, backstage_space.ACCOUNT_DATA_TYPE)] = {"room_id": SPACE}
    assert run(backstage_space.join_domain_bots_to_backstage_space(env.app)) == 1
    assert hs.membership(SPACE, DOMAIN_BOT) == "join"
    ((user, _token, body),) = hs.requests("POST", f"/rooms/{SPACE}/invite")
    assert (user, body["user_id"]) == (PRIMARY_BOT, DOMAIN_BOT)
    assert [c[:2] for c in hs.requests("POST", f"/join/{SPACE}")][-1] == (DOMAIN_BOT, "as-domain")
    # Idempotent: a plain join, no second invite.
    assert run(backstage_space.join_domain_bots_to_backstage_space(env.app)) == 1
    assert len(hs.requests("POST", f"/rooms/{SPACE}/invite")) == 1
    # Off: nothing.
    set_bridge(env, backstage_space_enabled=False)
    assert run(backstage_space.join_domain_bots_to_backstage_space(env.app)) == 0


def test_startup_and_switching_the_backstage_space_on_add_the_domain_bots(env, monkeypatch):
    from bridge import server

    calls = []

    def recorder(name):
        async def record(app):
            calls.append(name)
        return record

    monkeypatch.setattr(backstage_space, "join_domain_bots_to_backstage_space", recorder("join"))
    monkeypatch.setattr(server, "join_domain_bots_to_backstage_space", recorder("join"))
    for name in ("apply_room_settings", "unfollow_departed", "add_missing_widgets"):
        monkeypatch.setattr(server, name, recorder(name))
    run(server._startup_room_passes(env.app))
    assert calls[0] == "join"

    async def switched(on):
        previous = env.app.state.config
        set_bridge(env, backstage_space_enabled=on)
        await bridge_settings.reapply_settings(env.app, previous)
        await _drain(env.app)

    calls.clear()
    run(switched(True))
    assert calls == ["join"]
    calls.clear()
    run(switched(False))
    assert calls == []


# Invite levels


def test_invite_levels_at_creation(env, monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    async def bind(app, account, room_id):
        return account

    monkeypatch.setattr(profile_rooms, "add_bridge_widget", nothing)
    monkeypatch.setattr(profile_rooms, "bind_profile_room", bind)
    for name in ("_mark_profile_room", "_apply_banner", "send_bridge_info"):
        monkeypatch.setattr(remote_accounts, name, nothing)
    hs = env.homeserver
    account = SimpleNamespace(did="did:plc:alice", matrix_user_id=ALICE)
    run(profile_rooms.create_profile_room(env.app, account, name="Alice"))
    identity = RemoteIdentity("did:plc:ghost", "g.example.net", "https://pds")
    run(remote_accounts.create_remote_room(env.app, identity, GHOST, label="G", description=None, avatar_mxc=None, profile={}))
    set_bridge(env, profile_room_invite_level=5, ghost_room_invite_level=0)
    run(profile_rooms.create_profile_room(env.app, account, name="Alice"))
    run(remote_accounts.create_remote_room(env.app, identity, GHOST, label="G", description=None, avatar_mxc=None, profile={}))
    overrides = [body["power_level_content_override"] for _u, _t, body in hs.requests("POST", "/createRoom")]
    assert [o["invite"] for o in overrides] == [10, 10, 5, 0]
    assert overrides[0]["users"][ALICE] == 99


def test_a_profile_room_for_a_domain_user_is_invited_to_by_its_bot(env, monkeypatch):
    async def nothing(*args, **kwargs):
        return None

    async def bind(app, account, room_id):
        return account

    monkeypatch.setattr(profile_rooms, "add_bridge_widget", nothing)
    monkeypatch.setattr(profile_rooms, "bind_profile_room", bind)
    hs = env.homeserver
    run(profile_rooms.create_profile_room(env.app, SimpleNamespace(did="did:plc:carol", matrix_user_id=CAROL), name="Carol"))
    # Made by the domain bot itself, which invites as part of creating it.
    ((user, token, create),) = hs.requests("POST", "/createRoom")
    assert (user, token) == (DOMAIN_BOT, "as-domain")
    assert create["invite"] == [CAROL]
    assert hs.requests("POST", "/invite") == []


def test_invite_level_settings_validate(tmp_path):
    assert make_config(tmp_path).bridge.profile_room_invite_level == 10
    assert make_config(tmp_path, "\n  ghost_room_invite_level: 50").bridge.ghost_room_invite_level == 50
    for bad in ("101", "-1", "ten", "true"):
        with pytest.raises(ConfigError):
            make_config(tmp_path, f"\n  profile_room_invite_level: {bad}")
    definition = bridge_settings.definition_for("bridge.ghost_room_invite_level")
    assert definition.editable and definition.parse(20) == 20
    with pytest.raises(bridge_settings.SettingError):
        definition.parse(101)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def member_event(room_id, user, membership="join"):
    return {"type": "m.room.member", "room_id": room_id, "state_key": user, "content": {"membership": membership}}


async def _drain(app):
    while app.state.background_tasks:
        await asyncio.gather(*list(app.state.background_tasks))


def test_lazy_resync_of_a_profile_room(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={ALICE: 99}, members=(ALICE,), invite=0)
    run(env.repository.set_value("x", "y"))  # the database is ready

    async def profile_room(room_id):
        return SimpleNamespace(matrix_user_id=ALICE) if room_id == room else None

    env.repository.get_account_for_profile_room = profile_room
    clock = Clock()

    async def scenario():
        # Ghosts and bots changing membership don't start a check.
        assert not inviting.maybe_resync_invite_level(env.app, member_event(room, GHOST), clock=clock)
        assert not inviting.maybe_resync_invite_level(env.app, member_event(room, DOMAIN_BOT), clock=clock)
        assert inviting.maybe_resync_invite_level(env.app, member_event(room, "@zed:example.org"), clock=clock)
        await _drain(env.app)
        # Within the cooldown, nothing more, even after a change.
        hs.levels(room)["invite"] = 50
        clock.now += 60
        assert not inviting.maybe_resync_invite_level(env.app, member_event(room, ALICE, "leave"), clock=clock)
        await _drain(env.app)
        assert hs.levels(room)["invite"] == 50
        clock.now += inviting.RESYNC_COOLDOWN_SECONDS
        assert inviting.maybe_resync_invite_level(env.app, member_event(room, ALICE), clock=clock)
        await _drain(env.app)

    run(scenario())
    sent = hs.requests("PUT", "/state/m.room.power_levels")
    assert [(user, body["invite"]) for user, _t, body in sent] == [(PRIMARY_BOT, 10), (PRIMARY_BOT, 10)]
    assert hs.levels(room)["users"] == {PRIMARY_BOT: 100, ALICE: 99}  # the owner's level untouched


def test_lazy_resync_of_a_ghost_room_raises_a_domain_bot_too(env):
    hs = env.homeserver
    room = hs.add_room(PRIMARY_BOT, users={GHOST: 100}, members=(GHOST, DOMAIN_BOT, CAROL), invite=0)
    run(env.repository.save_remote_account(RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", GHOST, room)))
    assert run(inviting.resync_invite_level(env.app, room))
    assert hs.levels(room)["invite"] == 10
    assert hs.levels(room)["users"] == {PRIMARY_BOT: 100, GHOST: 100, DOMAIN_BOT: 10}
    # In line now: nothing sent.
    assert not run(inviting.resync_invite_level(env.app, room))
    # Any other room is left alone.
    other = hs.add_room(PRIMARY_BOT, invite=0)
    assert not run(inviting.resync_invite_level(env.app, other))
    assert len(hs.requests("PUT", "/state/m.room.power_levels")) == 1


def test_lazy_resync_leaves_adopted_rooms_alone(env):
    hs = env.homeserver
    # A room the owner made and the bridge adopted as their Profile Room.
    room = hs.add_room(ALICE, users={PRIMARY_BOT: 100}, members=(PRIMARY_BOT,), invite=0)

    async def profile_room(room_id):
        return SimpleNamespace(matrix_user_id=ALICE) if room_id == room else None

    env.repository.get_account_for_profile_room = profile_room
    assert not run(inviting.resync_invite_level(env.app, room))
    assert hs.levels(room)["invite"] == 0
    assert hs.requests("PUT", "/state/m.room.power_levels") == []
    # A linked Remote User Room another user made: also left alone.
    linked = hs.add_room(ALICE, users={PRIMARY_BOT: 100, GHOST: 100}, members=(PRIMARY_BOT, GHOST), invite=0)
    run(env.repository.save_remote_account(RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", GHOST, linked)))
    assert not run(inviting.resync_invite_level(env.app, linked))
    assert hs.requests("PUT", "/state/m.room.power_levels") == []


def test_lazy_resync_failures_are_logged_not_raised(env):
    async def broken(room_id):
        raise RuntimeError("database down")

    env.repository.get_account_for_profile_room = broken

    async def scenario():
        assert inviting.maybe_resync_invite_level(env.app, member_event("!x:example.org", ALICE))
        await _drain(env.app)

    run(scenario())


def test_bridge_info_drops_old_channel_names_only_on_a_profile_change() -> None:
    from bridge.bridge_info import _same

    content = {"bridgebot": "@bsky:example.org", "creator": "@bsky:example.org",
               "protocol": {"id": "atproto", "displayname": "AT Protocol"}, "channel": {"id": "did:plc:abc"}}
    old = {**content, "channel": {"id": "did:plc:abc", "displayname": "q", "avatar_url": "mxc://example.org/a"}}
    assert _same(old, content) and _same(content, content)
    assert not _same(old, content, tidy=True) and _same(content, content, tidy=True)
