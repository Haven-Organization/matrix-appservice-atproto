"""Additional domains' own bots (bridge.domain_bots): which token and user
each homeserver request acts with, the rooms a domain bot stands in for
the primary bot in, transactions from both registrations, invites, and
the bot DM made as the domain bot. Against an in-memory database and a
stand-in homeserver behind the real SynapseClient.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge import appservice_routes, commands, domain_bots
from bridge.appservice import build_registration
from bridge.appservice_routes import maybe_accept_invite, router as appservice_router
from bridge.config import load_config
from bridge.danger import _execute_replace_room
from bridge.domains import build_handle_domains, refresh_grant_domains
from bridge.membership import maybe_handle_join, maybe_handle_leave
from bridge.notifications import ensure_notifications_room
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.synapse_client import SynapseClient
from tests.test_bridge_settings import BASE_YAML

PRIMARY_BOT = "@bluesky:example.org"
DOMAIN_BOT = "@bluesky:example.com"
CAROL = "@carol:example.com"  # a user of the additional domain
ALICE = "@alice:example.org"
DAVE = "@dave:matrix.org"

DOMAINS = """
  additional_domains:
    - domain: example.com
      public_base_url: https://bridge.example.com
      as_token: as-domain
      hs_token: hs-domain
    - domain: example.net
      public_base_url: https://bridge.example.net
"""


def run(coroutine):
    return asyncio.run(coroutine)


def make_config(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML.replace("  admin_token: operator-secret", "  admin_token: operator-secret" + DOMAINS))
    return load_config(path)


class Homeserver:
    """Records every request: (method, path, acting user, token)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str | None, str]] = []
        self.bodies: list[dict] = []
        self.rooms = 0
        self.members: dict[str, list[str]] = {}
        self.encrypted: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.calls.append((request.method, path, request.url.params.get("user_id"), token))
        self.bodies.append(json.loads(request.content) if request.content else {})
        if path.endswith("/createRoom"):
            self.rooms += 1
            return httpx.Response(200, json={"room_id": f"!room{self.rooms}:example.org"})
        if path.endswith("/register"):
            return httpx.Response(200, json={"user_id": "@bluesky:example.org"})
        if "/send/" in path:
            return httpx.Response(200, json={"event_id": f"$sent{len(self.calls)}"})
        if path.endswith("/joined_members"):
            room = path.split("/rooms/")[1].split("/")[0]
            return httpx.Response(200, json={"joined": {m: {} for m in self.members.get(room, [])}})
        if path.endswith("/capabilities"):
            return httpx.Response(200, json={"capabilities": {"m.room_versions": {"default": "10"}}})
        if "/state/m.room.encryption" in path:
            room = path.split("/rooms/")[1].split("/")[0]
            if room in self.encrypted:
                return httpx.Response(200, json={"algorithm": "m.megolm.v1.aes-sha2"})
            return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
        if request.method == "GET" and "/state/" in path:
            return httpx.Response(404, json={"errcode": "M_NOT_FOUND"})
        return httpx.Response(200, json={})

    def sent(self, room_id: str) -> list[tuple[str | None, str, dict]]:
        """Messages sent to ``room_id``: (user, token, content)."""
        return [
            (user, token, body)
            for (method, path, user, token), body in zip(self.calls, self.bodies)
            if f"/rooms/{room_id}/send/" in path
        ]


@pytest.fixture
def env(tmp_path):
    config = make_config(tmp_path)
    homeserver = Homeserver()
    synapse = SynapseClient("http://hs.invalid", as_token="as-secret")
    synapse._client = httpx.AsyncClient(base_url="http://hs.invalid", transport=httpx.MockTransport(homeserver.handler))
    repository = SqliteBridgeRepository(":memory:")
    app = FastAPI()
    app.state.config = config
    app.state.repository = repository
    app.state.synapse = synapse
    app.state.handle_policy = build_handle_domains(config)
    app.include_router(appservice_router)
    run(domain_bots.load(app))
    return SimpleNamespace(app=app, config=config, synapse=synapse, homeserver=homeserver, repository=repository,
                           request=SimpleNamespace(app=app))


def test_which_bots_there_are(env):
    config = env.config
    assert list(domain_bots.domain_bots(config)) == [DOMAIN_BOT]  # example.net has no bot
    assert domain_bots.domain_bot_for_user(config, CAROL) == DOMAIN_BOT
    assert domain_bots.domain_bot_for_user(config, "@erin:example.net") is None
    assert domain_bots.domain_bot_for_user(config, ALICE) is None
    for bot in (PRIMARY_BOT, DOMAIN_BOT):
        assert commands.is_own_bot(config, bot) and commands.is_bridge_user(config, bot) and commands.is_bot_user(config, bot)
    assert not commands.is_own_bot(config, CAROL)
    # Commands addressed to the domain bot, by mention or by its MXID typed out.
    assert commands.message_addresses_bot({"body": "hi", "m.mentions": {"user_ids": [DOMAIN_BOT]}}, config)
    assert commands.message_addresses_bot({"body": f"{DOMAIN_BOT} help"}, config)
    assert not commands.message_addresses_bot({"body": "@bluesky:example.net help"}, config)


def test_token_per_acting_user(env):
    synapse, homeserver = env.synapse, env.homeserver
    run(synapse.set_display_name(DOMAIN_BOT, "Bluesky Bridge"))
    run(synapse.set_display_name(PRIMARY_BOT, "Bluesky Bridge"))
    run(synapse.set_display_name("@at_abc:example.org", "Ghost"))
    run(synapse.register_appservice_user("bluesky", server_name="example.com"))
    run(synapse.register_appservice_user("bluesky"))
    run(synapse.create_room(as_user_id=DOMAIN_BOT, invite=[CAROL], power_level_users={CAROL: 50}))
    assert [(user, token) for _m, _p, user, token in homeserver.calls if _p != "/_matrix/client/v3/capabilities"] == [
        (DOMAIN_BOT, "as-domain"), (PRIMARY_BOT, "as-secret"), ("@at_abc:example.org", "as-secret"),
        (None, "as-domain"), (None, "as-secret"), (DOMAIN_BOT, "as-domain"),
    ]


def test_primary_bot_acts_as_the_domain_bot_in_its_rooms(env):
    synapse, homeserver = env.synapse, env.homeserver
    run(domain_bots.record_room(env.app, "!dm:example.com", DOMAIN_BOT))
    assert run(env.repository.get_value("domain_bot_room:!dm:example.com")) == DOMAIN_BOT
    run(synapse.send_message_event("!dm:example.com", {"body": "hi"}, as_user_id=PRIMARY_BOT))
    run(synapse.send_state_event("!dm:example.com", "m.room.topic", {"topic": "t"}, as_user_id=PRIMARY_BOT))
    run(synapse.get_room_state("!dm:example.com", "m.room.name", as_user_id=PRIMARY_BOT))
    run(synapse.invite_user("!dm:example.com", CAROL, as_user_id=PRIMARY_BOT))
    run(synapse.redact_event("!dm:example.com", "$x", as_user_id=PRIMARY_BOT))
    # Elsewhere, and for anyone but the primary bot, nothing changes.
    run(synapse.send_message_event("!other:example.org", {"body": "hi"}, as_user_id=PRIMARY_BOT))
    run(synapse.send_message_event("!dm:example.com", {"body": "hi"}, as_user_id="@at_abc:example.org"))
    assert [(user, token) for _m, _p, user, token in homeserver.calls] == [(DOMAIN_BOT, "as-domain")] * 5 + [
        (PRIMARY_BOT, "as-secret"), ("@at_abc:example.org", "as-secret"),
    ]
    # Kept across a restart: a new client is told again at startup.
    fresh = SynapseClient("http://hs.invalid", as_token="as-secret")
    env.app.state.synapse = fresh
    run(domain_bots.load(env.app))
    assert fresh.acting_user(PRIMARY_BOT, "!dm:example.com") == DOMAIN_BOT
    env.app.state.synapse = synapse
    run(domain_bots.forget_room(env.app, "!dm:example.com"))
    assert synapse.acting_user(PRIMARY_BOT, "!dm:example.com") == PRIMARY_BOT
    assert run(env.repository.get_value("domain_bot_room:!dm:example.com")) is None


def test_both_registrations_hs_tokens_are_accepted(env, monkeypatch):
    handled = []

    async def handle(request, event):
        handled.append(event["event_id"])

    monkeypatch.setattr(appservice_routes, "handle_event", handle)
    client = TestClient(env.app)
    body = {"events": [{"event_id": "$a", "type": "m.room.message", "room_id": "!r:example.org"}]}
    url = "/_matrix/app/v1/transactions/1"
    assert client.put(url, json=body, headers={"Authorization": "Bearer hs-secret"}).status_code == 200
    assert client.put(url, json=body, headers={"Authorization": "Bearer hs-domain"}).status_code == 200
    assert client.put(url + "?access_token=hs-domain", json=body).status_code == 200
    for bad in ({"Authorization": "Bearer as-domain"}, {"Authorization": "Bearer nope"}, {}):
        assert client.put(url, json=body, headers=bad).status_code == 403
    # The same event from the second registration was not handled again.
    assert handled == ["$a"]


def test_an_event_from_two_transactions_at_once_is_handled_once(env, monkeypatch):
    handled = []

    async def handle(request, event):
        await asyncio.sleep(0.01)  # still handling when the other transaction arrives
        handled.append(event["event_id"])

    monkeypatch.setattr(appservice_routes, "handle_event", handle)
    events = [{"event_id": f"${n}", "type": "m.room.message", "room_id": "!r:example.org"} for n in range(3)]

    class Request:
        def __init__(self, token):
            self.app = env.app
            self.token = token

        async def json(self):
            return {"events": events}

    async def both():
        await asyncio.gather(
            appservice_routes._handle_transaction(Request("hs-secret"), "1", "Bearer hs-secret", None),
            appservice_routes._handle_transaction(Request("hs-domain"), "7", "Bearer hs-domain", None),
        )

    run(both())
    assert sorted(handled) == ["$0", "$1", "$2"]
    assert appservice_routes._in_flight == set()
    assert all(run(env.repository.has_processed_event(f"${n}")) for n in range(3))


def invite(room_id, sender, *, direct=True):
    return {"type": "m.room.member", "state_key": DOMAIN_BOT, "sender": sender, "room_id": room_id,
            "event_id": "$invite", "content": {"membership": "invite", "is_direct": direct}}


def grant(env, user, *, domain=None, rule_type="mxid", tier="full"):
    run(env.repository.add_third_party_allow(rule_type, user, tier, granted_by=ALICE, now="2026-01-01T00:00:00Z",
                                             domain=domain))
    run(refresh_grant_domains(env.app))


def test_invited_by_a_user_of_its_domain(env):
    grant(env, CAROL)
    assert run(maybe_accept_invite(env.request, invite("!carol:example.com", CAROL)))
    homeserver = env.homeserver
    first_post = next(call for call in homeserver.calls if call[0] == "POST")
    assert first_post == ("POST", "/_matrix/client/v3/join/!carol:example.com", DOMAIN_BOT, "as-domain")
    assert domain_bots.room_bot(env.app, "!carol:example.com") == DOMAIN_BOT
    (welcome,) = homeserver.sent("!carol:example.com")
    assert welcome[:2] == (DOMAIN_BOT, "as-domain") and "]create profile" in welcome[2]["body"]
    # Its own join, and Carol's, aren't taken for a user joining.
    join = {"type": "m.room.member", "state_key": DOMAIN_BOT, "room_id": "!carol:example.com",
            "content": {"membership": "join"}}
    assert not run(maybe_handle_join(env.request, join))
    # Removed from the room: the primary bot acts there again.
    left = {**join, "content": {"membership": "leave"}}
    assert run(maybe_handle_leave(env.request, left))
    assert domain_bots.room_bot(env.app, "!carol:example.com") is None


def test_invited_by_anyone_else(env):
    grant(env, DAVE)
    for room, inviter in (("!dave:matrix.org", DAVE), ("!alice:example.org", ALICE)):
        assert run(maybe_accept_invite(env.request, invite(room, inviter)))
        assert domain_bots.room_bot(env.app, room) == DOMAIN_BOT  # joined, as the primary bot would
        assert env.homeserver.sent(room) == []  # but no welcome
    # A ghost of the bridge's: joined silently, never made the domain bot's room.
    assert run(maybe_accept_invite(env.request, invite("!ghost:example.org", "@at_x:example.org")))
    assert ("POST", "/_matrix/client/v3/join/!ghost:example.org", DOMAIN_BOT, "as-domain") in env.homeserver.calls
    assert domain_bots.room_bot(env.app, "!ghost:example.org") is None
    assert env.homeserver.sent("!ghost:example.org") == []
    # Still warned about an encrypted room, as the primary bot does.
    env.homeserver.encrypted.add("!secret:matrix.org")
    run(maybe_accept_invite(env.request, invite("!secret:matrix.org", DAVE)))
    (warning,) = env.homeserver.sent("!secret:matrix.org")
    assert warning[0] == DOMAIN_BOT and "encrypted" in warning[2]["body"]


def test_invited_where_the_primary_bot_already_is(env):
    grant(env, CAROL)
    env.homeserver.members["!profile:example.org"] = [PRIMARY_BOT, CAROL, DOMAIN_BOT]
    assert run(maybe_accept_invite(env.request, invite("!profile:example.org", CAROL)))
    assert ("POST", "/_matrix/client/v3/rooms/!profile:example.org/leave", DOMAIN_BOT, "as-domain") in env.homeserver.calls
    assert domain_bots.room_bot(env.app, "!profile:example.org") is None
    assert env.homeserver.sent("!profile:example.org") == []


def test_the_primary_bot_invited_into_a_domain_bot_room_takes_over(env):
    run(domain_bots.record_room(env.app, "!dm:example.com", DOMAIN_BOT))
    event = {**invite("!dm:example.com", CAROL), "state_key": PRIMARY_BOT}
    assert run(maybe_accept_invite(env.request, event))
    joins = [call for call in env.homeserver.calls if call[0] == "POST" and "/join/" in call[1]]
    assert joins[0][:4] == ("POST", "/_matrix/client/v3/join/!dm:example.com", PRIMARY_BOT, "as-secret")
    assert domain_bots.room_bot(env.app, "!dm:example.com") is None


def test_the_primary_bot_invited_into_a_domain_bots_space_only_joins(env):
    # The domain bot made it and has the power there: it keeps acting.
    run(domain_bots.record_room(env.app, "!space:example.com", DOMAIN_BOT))
    run(env.repository.set_user_space(CAROL, "!space:example.com"))
    event = {**invite("!space:example.com", CAROL), "state_key": PRIMARY_BOT}
    assert run(maybe_accept_invite(env.request, event))
    joins = [call for call in env.homeserver.calls if call[0] == "POST" and "/join/" in call[1]]
    assert [call[:4] for call in joins] == [
        ("POST", "/_matrix/client/v3/join/!space:example.com", PRIMARY_BOT, "as-secret")
    ]
    assert domain_bots.room_bot(env.app, "!space:example.com") == DOMAIN_BOT


def test_the_bot_dm_is_made_by_the_domain_bot(env):
    room_id = run(ensure_notifications_room(env.app, CAROL))
    create = next(call for call in env.homeserver.calls if call[1].endswith("/createRoom"))
    assert create[2:] == (DOMAIN_BOT, "as-domain")
    created = env.homeserver.bodies[env.homeserver.calls.index(create)]
    assert created["invite"] == [CAROL] and created["is_direct"]
    assert domain_bots.room_bot(env.app, room_id) == DOMAIN_BOT
    # Everything in it (widget, welcome) is done as the domain bot.
    in_room = [call for call in env.homeserver.calls if f"/rooms/{room_id}/" in call[1]]
    assert in_room and all(call[2:] == (DOMAIN_BOT, "as-domain") for call in in_room)
    # A user of the primary server name, or of a domain without a bot, gets the primary bot's.
    for user in (ALICE, "@erin:example.net"):
        before = len(env.homeserver.calls)
        other = run(ensure_notifications_room(env.app, user))
        assert domain_bots.room_bot(env.app, other) is None
        creates = [call for call in env.homeserver.calls[before:] if call[1].endswith("/createRoom")]
        assert creates and all(call[2:] == (PRIMARY_BOT, "as-secret") for call in creates)


def test_registration_is_pinned_with_a_domain_bot(env, tmp_path):
    users = build_registration(env.config)["namespaces"]["users"]
    assert [u["regex"] for u in users] == ["@at_.*:example\\.org", "@bluesky:example\\.org"]
    path = tmp_path / "plain.yaml"
    path.write_text(BASE_YAML)
    plain = build_registration(load_config(path))["namespaces"]["users"]
    assert [u["regex"] for u in plain] == ["@at_.*", "@bluesky"]


def test_a_grant_on_its_domain_makes_a_third_party_its_user(env):
    users_bot = lambda user: run(domain_bots.users_domain_bot(env.app, user))  # noqa: E731
    assert users_bot(CAROL) == DOMAIN_BOT and users_bot(ALICE) is None
    assert users_bot(DAVE) is None  # no grant
    grant(env, DAVE)
    assert users_bot(DAVE) is None  # granted, on the primary domain
    grant(env, DAVE, domain="example.com")
    assert users_bot(DAVE) == DOMAIN_BOT
    grant(env, "@erin:example.net", domain="example.net")
    assert users_bot("@erin:example.net") is None  # that domain has no bot
    # A homeserver's grant naming the domain, but this one user banned.
    grant(env, "matrix.org", rule_type="homeserver", domain="example.com")
    assert users_bot("@frank:matrix.org") == DOMAIN_BOT
    grant(env, "@frank:matrix.org", tier="banned")
    assert users_bot("@frank:matrix.org") is None
    # With third-party access off, nobody of another homeserver is anyone's.
    config = env.config
    env.app.state.config = dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, third_party_access=False))
    assert users_bot(DAVE) is None and users_bot(CAROL) == DOMAIN_BOT


def test_a_third_party_granted_its_domain_is_welcomed_by_its_bot(env):
    grant(env, DAVE, domain="example.com")
    assert run(maybe_accept_invite(env.request, invite("!dave:matrix.org", DAVE)))
    assert domain_bots.room_bot(env.app, "!dave:matrix.org") == DOMAIN_BOT
    (welcome,) = env.homeserver.sent("!dave:matrix.org")
    assert welcome[:2] == (DOMAIN_BOT, "as-domain") and "]create profile" in welcome[2]["body"]
    # Banned, or of another homeserver with no grant: joined, but no welcome.
    grant(env, "matrix.org", rule_type="homeserver", domain="example.com")
    grant(env, "@frank:matrix.org", tier="banned")
    for room, inviter in (("!frank:matrix.org", "@frank:matrix.org"), ("!gina:example.net", "@gina:example.net")):
        assert run(maybe_accept_invite(env.request, invite(room, inviter)))
        assert domain_bots.room_bot(env.app, room) == DOMAIN_BOT
        assert env.homeserver.sent(room) == []


def test_the_primary_bot_welcomes_granted_third_parties_only(env):
    grant(env, DAVE)
    for room, inviter in (("!dave:matrix.org", DAVE), ("!gina:example.net", "@gina:example.net")):
        event = {**invite(room, inviter), "state_key": PRIMARY_BOT}
        assert run(maybe_accept_invite(env.request, event))
    (welcome,) = env.homeserver.sent("!dave:matrix.org")
    assert welcome[0] == PRIMARY_BOT and "]create profile" in welcome[2]["body"]
    assert env.homeserver.sent("!gina:example.net") == []


def creates(env, since):
    """The rooms created since call ``since``, but for spaces: (acting user, token)."""
    homeserver = env.homeserver
    return [
        call[2:] for call, body in zip(homeserver.calls[since:], homeserver.bodies[since:])
        if call[1].endswith("/createRoom") and (body.get("creation_content") or {}).get("type") != "m.space"
    ]


def test_a_third_party_granted_its_domain_gets_its_bot_dm(env):
    grant(env, DAVE, domain="example.com")
    room_id = run(ensure_notifications_room(env.app, DAVE))
    assert creates(env, 0) == [(DOMAIN_BOT, "as-domain")]
    assert domain_bots.room_bot(env.app, room_id) == DOMAIN_BOT
    # Granted on the primary domain: the primary bot's, as before.
    grant(env, "@erin:matrix.org")
    before = len(env.homeserver.calls)
    other = run(ensure_notifications_room(env.app, "@erin:matrix.org"))
    assert domain_bots.room_bot(env.app, other) is None
    assert creates(env, before) == [(PRIMARY_BOT, "as-secret")]

    # Replaced: the new one is the domain bot's too.
    before = len(env.homeserver.calls)
    run(_execute_replace_room(env.request, sender=DAVE, room_id=room_id, args={}))
    assert creates(env, before) == [(DOMAIN_BOT, "as-domain")]
    new_room = run(env.repository.get_notifications_room(DAVE))
    assert new_room != room_id and domain_bots.room_bot(env.app, new_room) == DOMAIN_BOT
