"""The ``matrix-only`` grant tier (``bridge.third_party``): let into the
bridge's rooms like a granted user, but no identity, no commands beyond
``help`` (and ``delete profile`` with an identity left over), a read-only
widget, no welcome, and nothing bridged.

Run with: python -m pytest tests
"""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bridge.widget as widget
from bridge import domain_bots, posters, widget_outsiders
from bridge.appservice_routes import maybe_accept_invite
from bridge.domains import build_handle_domains, refresh_grant_domains
from bridge.membership import maybe_handle_join, maybe_handle_knock
from bridge.repository import RemoteAccount
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.synapse_client import SynapseClient
from bridge.third_party import (
    MATRIX_ONLY_REFUSAL,
    is_matrix_only,
    may_enter_rooms,
    may_use_bridge,
    resolve_third_party_tier,
)
from tests import test_domain_bot_invites as invites
from tests import test_domain_bots as bots
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, DAVE, run

env = test_identities.env

ERIN = "@erin:matrix.org"
FRANK = "@frank:matrix.org"


def grant(env, rule_type, value, tier, domain=None):
    run(env.repository.add_third_party_allow(rule_type, value, tier, granted_by=ADMIN, now="t", domain=domain))
    run(refresh_grant_domains(env.app))


def access(env, user):
    return (run(may_use_bridge(env.app, user)), run(may_enter_rooms(env.app, user)), run(is_matrix_only(env.app, user)))


# precedence


def test_precedence(env):
    nothing, full, matrix_only = (False, False, False), (True, True, False), (False, True, True)
    assert access(env, DAVE) == nothing
    assert access(env, ALICE) == full  # a local user, whatever the grants
    # A homeserver's matrix-only grant.
    grant(env, "homeserver", "matrix.org", "matrix-only")
    assert access(env, DAVE) == access(env, ERIN) == matrix_only
    # A user's own full grant beats it, and a ban beats it too.
    grant(env, "mxid", DAVE, "full")
    grant(env, "mxid", FRANK, "banned")
    assert access(env, DAVE) == full and access(env, FRANK) == nothing and access(env, ERIN) == matrix_only
    # A user's own matrix-only grant beats their homeserver's full one.
    grant(env, "homeserver", "matrix.org", "full")
    grant(env, "mxid", DAVE, "matrix-only")
    assert access(env, DAVE) == matrix_only and access(env, ERIN) == full
    assert run(resolve_third_party_tier(env.app, DAVE)) == "matrix-only"
    # Third-party access off: nobody of another homeserver gets in at all.
    env.app.state.config = dataclasses.replace(
        env.config, bridge=dataclasses.replace(env.config.bridge, third_party_access=False))
    assert access(env, DAVE) == access(env, ERIN) == nothing
    assert access(env, ALICE) == full


# commands


def test_granting_by_command(env):
    said = env.say(ADMIN, "]allow mxid @dave:matrix.org matrix-only")
    assert said.startswith("Allowed @dave:matrix.org into this bridge's rooms. Matrix-only:")
    assert run(is_matrix_only(env.app, DAVE))
    assert env.app.state.handle_policy.user_domain(DAVE) == "example.org"
    said = env.say(ADMIN, "]allow mxid @dave:matrix.org matrix-only domain example.com")
    assert "They belong to example.com: its bot invites them where it can." in said
    assert env.app.state.handle_policy.user_domain(DAVE) == "example.com"
    assert "- @dave:matrix.org: matrix-only, domain example.com" in env.say(ADMIN, "]allowed")
    # Back to full, keeping the domain.
    assert env.say(ADMIN, "]allow mxid @dave:matrix.org").startswith("Allowed @dave:matrix.org to use this bridge.")
    assert run(may_use_bridge(env.app, DAVE)) and env.app.state.handle_policy.user_domain(DAVE) == "example.com"
    assert "Usage:" in env.say(ADMIN, "]allow mxid @dave:matrix.org shadow")


@pytest.mark.parametrize("domain", [None, "example.com"])
def test_granting_a_homeserver_by_command(env, domain):
    warning = env.say(ADMIN, "]allow homeserver matrix.org matrix-only" + (f" domain {domain}" if domain else ""))
    assert "EVERY user on matrix.org into this bridge's rooms, Matrix-only" in warning
    assert not run(may_enter_rooms(env.app, DAVE))
    event_id = f"$event{len(env.synapse.sent)}"
    confirmed = env.say(ADMIN, "confirm", reply_to=event_id)
    assert confirmed.startswith("Allowed every user on matrix.org into this bridge's rooms. Matrix-only:")
    assert ("They belong to example.com" in confirmed) == (domain is not None)
    assert access(env, DAVE) == (False, True, True)
    assert env.app.state.handle_policy.user_domain(DAVE) == (domain or "example.org")


def test_commands_are_refused(env):
    grant(env, "mxid", DAVE, "matrix-only")
    for command in ("]create profile", "]id", "]follow someone.example.org", "]posters", "]set", "]widget",
                    "]delete profile"):
        assert env.say(DAVE, command) == MATRIX_ONLY_REFUSAL, command
    assert run(env.repository.get_account_for_user(DAVE)) is None
    # Help lists nothing they can't run: only help itself.
    every = env.say(DAVE, "]help all")
    assert "]help" in every
    for command in ("]create profile", "]delete profile", "]posters", "]follow ", "]allow "):
        assert command not in every


def test_an_earlier_identity_stays_and_may_be_deleted(env):
    grant(env, "mxid", DAVE, "full")
    assert "Created your Bluesky identity" in env.say(DAVE, "]create profile")
    grant(env, "mxid", DAVE, "matrix-only")
    assert run(env.repository.get_account_for_user(DAVE)) is not None  # kept, parked
    assert env.say(DAVE, "]id") == MATRIX_ONLY_REFUSAL
    assert "]delete profile" in env.say(DAVE, "]help all")
    assert "permanently delete your Bluesky identity" in env.say(DAVE, "]delete profile")


# nothing bridged


def test_nothing_they_do_goes_out(env):
    grant(env, "homeserver", "matrix.org", "matrix-only")
    # No identity, so nothing acts for them, and none is made.
    assert run(posters.posting_account(env.app, DAVE, "!anywhere:example.org")) == (None, False)
    assert run(env.repository.get_account_for_user(DAVE)) is None
    # Not even as an allowed poster of someone else's Profile Room.
    env.say(ALICE, "]create profile")
    alice = run(env.repository.get_account_for_user(ALICE))
    run(posters._save(env.repository, alice.did, [DAVE]))
    assert DAVE in run(posters.list_posters(env.repository, alice.did))
    assert not run(posters.is_poster(env.repository, alice, DAVE, config=env.app.state.config))
    assert run(posters.posting_account(env.app, DAVE, alice.profile_room_id)) == (None, False)
    assert env.say(DAVE, "]repost", room=alice.profile_room_id) == MATRIX_ONLY_REFUSAL
    # A full grant of their own makes them a poster again.
    grant(env, "mxid", DAVE, "full")
    assert run(posters.is_poster(env.repository, alice, DAVE, config=env.app.state.config))
    # An identity left from an earlier full grant stays parked.
    env.say(DAVE, "]create profile")
    grant(env, "mxid", DAVE, "matrix-only")
    assert run(posters.posting_account(env.app, DAVE, "!anywhere:example.org")) == (None, False)


# widget


@pytest.fixture
def web(env):
    env.app.state.base_config = env.config
    env.app.state.handle_prober = None
    env.app.state.http_client = env.app.state.service_client = None
    env.app.state.background_tasks = set()
    env.app.include_router(widget.router)
    env.client = TestClient(env.app)
    return env


def auth(user):
    return {"Authorization": f"Bearer {widget._new_session(user)}"}


@pytest.mark.parametrize("rule_type,value", [("mxid", DAVE), ("homeserver", "matrix.org")])
@pytest.mark.parametrize("domain", [None, "example.com"])
def test_granting_in_the_widget(web, rule_type, value, domain):
    if rule_type == "homeserver":
        run(web.repository.set_notifications_room(ADMIN, "!notes:example.org"))
    body = {"rule_type": rule_type, "value": value, "tier": "matrix-only"}
    if domain:
        body["domain"] = domain
    answer = web.client.post("/widget/api/admin/allow", json=body, headers=auth(ADMIN)).json()
    if rule_type == "homeserver":
        assert "EVERY user on matrix.org into this bridge's rooms, Matrix-only" in web.synapse.sent[-1][1]["body"]
        web.say(ADMIN, "confirm", room="!notes:example.org", reply_to=f"$event{len(web.synapse.sent)}")
    else:
        assert answer["messages"][0].startswith(f"Allowed {DAVE} into this bridge's rooms.")
    [listed] = web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()["grants"]
    assert (listed["rule_type"], listed["value"], listed["tier"], listed["domain"]) == (rule_type, value, "matrix-only", domain)
    assert access(web, DAVE) == (False, True, True)
    bad = {**body, "tier": "shadow"}
    assert web.client.post("/widget/api/admin/allow", json=bad, headers=auth(ADMIN)).status_code == 400


def test_the_widget_is_read_only(web, monkeypatch):
    grant(web, "mxid", DAVE, "matrix-only")
    config = web.app.state.config
    monkeypatch.setattr(web.app.state, "config", dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, widget_other_homeservers=True)))

    async def verify(request, server_name, token):
        return DAVE

    monkeypatch.setattr(widget_outsiders, "verify", verify)
    signed_in = web.client.post("/widget/api/session", json={"access_token": "t", "matrix_server_name": "matrix.org"}).json()
    assert signed_in["outsider"] is True  # the outsiders' read-only session
    headers = {"Authorization": f"Bearer {signed_in['session_id']}"}
    profile = web.client.get("/widget/api/context", headers=headers).json()["profile"]
    assert (profile["access"], profile["problem"]) == ("matrix-only", MATRIX_ONLY_REFUSAL)
    # Someone of another homeserver without a grant gets no such notice.
    other = web.client.get("/widget/api/context", headers=auth(ERIN)).json()["profile"]
    assert (other["access"], other["problem"]) == ("none", None)
    refused = web.client.post("/widget/api/create_profile", json={}, headers=headers)
    assert refused.status_code == 403
    assert run(web.repository.get_account_for_user(DAVE)) is None


# rooms: knocks, the domain bot, no welcome


def test_knocks_are_accepted_by_the_ghost_or_the_domain_bot(tmp_path):
    env = invites.build_env(tmp_path)
    hs = env.homeserver
    room = hs.add_room(invites.PRIMARY_BOT, users={invites.GHOST: 100}, members=(invites.GHOST,), invite=10)
    run(env.repository.save_remote_account(
        RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", invites.GHOST, room)))
    knock = {"type": "m.room.member", "room_id": room, "content": {"membership": "knock"}}

    def inviters(user):
        return [c[0] for c in hs.requests("POST", "/invite") if c[2]["user_id"] == user]

    # No grant: left for someone inside.
    assert not run(maybe_handle_knock(env.request, {**knock, "state_key": DAVE}))
    # Matrix-only on the primary domain: the ghost lets them in.
    invites.grant(env, DAVE, tier="matrix-only")
    assert run(maybe_handle_knock(env.request, {**knock, "state_key": DAVE}))
    assert inviters(DAVE) == [invites.GHOST]
    # On the additional domain (a homeserver grant): its bot does.
    invites.grant(env, "matrix.org", rule_type="homeserver", tier="matrix-only", domain="example.com")
    assert run(domain_bots.users_domain_bot(env.app, ERIN)) == invites.DOMAIN_BOT
    assert run(maybe_handle_knock(env.request, {**knock, "state_key": ERIN}))
    assert inviters(ERIN) == [invites.DOMAIN_BOT]
    # Banned, though their homeserver's grant is matrix-only.
    invites.grant(env, FRANK, tier="banned")
    assert not run(maybe_handle_knock(env.request, {**knock, "state_key": FRANK}))
    # Joining gives them no space: they aren't a user of the bridge.
    join = {"type": "m.room.member", "room_id": room, "state_key": ERIN, "content": {"membership": "join"}}
    assert not run(maybe_handle_join(env.request, join))


@pytest.fixture
def bots_env(tmp_path):
    config = bots.make_config(tmp_path)
    homeserver = bots.Homeserver()
    synapse = SynapseClient("http://hs.invalid", as_token="as-secret")
    synapse._client = httpx.AsyncClient(base_url="http://hs.invalid", transport=httpx.MockTransport(homeserver.handler))
    app = FastAPI()
    app.state.config = config
    app.state.repository = SqliteBridgeRepository(":memory:")
    app.state.synapse = synapse
    app.state.handle_policy = build_handle_domains(config)
    run(domain_bots.load(app))
    return SimpleNamespace(app=app, config=config, homeserver=homeserver, repository=app.state.repository,
                           request=SimpleNamespace(app=app))


def test_no_welcome(bots_env):
    env = bots_env
    bots.grant(env, DAVE, tier="matrix-only", domain="example.com")
    bots.grant(env, ERIN, tier="matrix-only")
    # Their domain bot, invited to a DM: joins, but says nothing.
    assert run(maybe_accept_invite(env.request, bots.invite("!dave:matrix.org", DAVE)))
    assert domain_bots.room_bot(env.app, "!dave:matrix.org") == bots.DOMAIN_BOT
    assert env.homeserver.sent("!dave:matrix.org") == []
    # The primary bot neither.
    event = {**bots.invite("!erin:matrix.org", ERIN), "state_key": bots.PRIMARY_BOT}
    assert run(maybe_accept_invite(env.request, event))
    assert env.homeserver.sent("!erin:matrix.org") == []
    # With a full grant, the same DM gets the welcome.
    bots.grant(env, DAVE, domain="example.com")
    assert run(maybe_accept_invite(env.request, bots.invite("!dave2:matrix.org", DAVE)))
    (welcome,) = env.homeserver.sent("!dave2:matrix.org")
    assert "]create profile" in welcome[2]["body"]
    # No notifications room was made for them.
    assert run(env.repository.get_notifications_room(DAVE)) is None
    assert run(env.repository.get_notifications_room(ERIN)) is None


# the bridge's own homeserver needs no grant


def _same_homeserver(env):
    from tests.test_local_domains import with_same_homeserver

    env.config = env.app.state.config = with_same_homeserver(env.config, True)


@pytest.mark.parametrize("server", ["example.org", "Example.ORG", "example.com"])
@pytest.mark.parametrize("tier", ["", " matrix-only", " full"])
def test_no_grant_for_the_bridges_own_homeserver(env, server, tier):
    _same_homeserver(env)
    said = env.say(ADMIN, f"]allow homeserver {server}{tier}")
    assert said == f"{server.lower()} is this bridge's own homeserver: its users are local and need no grant."
    assert run(env.repository.list_third_party_allows()) == []


def test_a_non_local_additional_domain_may_still_be_granted(env):
    # example.com is not same_homeserver here: its users are third parties.
    assert "EVERY user on example.com" in env.say(ADMIN, "]allow homeserver example.com matrix-only")


def test_a_confirm_after_the_name_became_local_grants_nothing(env):
    env.say(ADMIN, "]allow homeserver example.com matrix-only")
    event_id = f"$event{len(env.synapse.sent)}"
    _same_homeserver(env)
    assert "need no grant" in env.say(ADMIN, "confirm", reply_to=event_id)
    assert run(env.repository.list_third_party_allows()) == []


def test_no_grant_for_the_bridges_own_homeserver_in_the_widget(web):
    _same_homeserver(web)
    for server in ("example.org", "EXAMPLE.com"):
        body = {"rule_type": "homeserver", "value": server, "tier": "matrix-only"}
        answer = web.client.post("/widget/api/admin/allow", json=body, headers=auth(ADMIN)).json()
        assert answer["messages"] == [f"{server.lower()} is this bridge's own homeserver: its users are local and need no grant."]
    assert web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()["grants"] == []


def test_local_users_are_never_matrix_only_posters(env):
    env.say(ALICE, "]create profile")
    alice = run(env.repository.get_account_for_user(ALICE))
    bob = "@bob:example.org"
    run(posters._save(env.repository, alice.did, [bob]))
    # A row that should never exist (written past the command): ignored for a local user.
    grant(env, "homeserver", "example.org", "matrix-only")
    grant(env, "mxid", bob, "matrix-only")
    assert run(posters.is_poster(env.repository, alice, bob, config=env.app.state.config))
    # A ban still counts, as before.
    grant(env, "mxid", bob, "banned")
    assert not run(posters.is_poster(env.repository, alice, bob, config=env.app.state.config))


def test_their_own_earlier_posts_may_still_be_taken_down(env, monkeypatch):
    from bridge.profile_posts import maybe_handle_redaction
    from bridge.repository import RecordRow

    grant(env, "mxid", DAVE, "full")
    env.say(DAVE, "]create profile")
    dave = run(env.repository.get_account_for_user(DAVE))
    grant(env, "mxid", DAVE, "matrix-only")
    rows = {"$old": [RecordRow(dave.did, "app.bsky.feed.post", "rkey1", "cid", "{}", "$old")]}

    async def records(event_id):
        return rows.get(event_id, [])

    deleted = []

    async def apply_writes(did, writes):
        deleted.append((did, [(w.action, w.collection, w.rkey) for w in writes]))

    monkeypatch.setattr(env.repository, "get_records_for_event", records)
    monkeypatch.setattr(env.app.state.pds, "apply_writes", apply_writes)
    redaction = {"type": "m.room.redaction", "sender": DAVE, "room_id": "!somewhere:example.org", "redacts": "$old",
                 "content": {}}
    assert run(maybe_handle_redaction(SimpleNamespace(app=env.app), redaction))
    assert deleted == [(dave.did, [("delete", "app.bsky.feed.post", "rkey1")])]
    # Anything else they do stays put: the identity no longer acts for them.
    assert not run(may_use_bridge(env.app, DAVE))
    assert run(posters.posting_account(env.app, DAVE, "!somewhere:example.org")) == (None, False)
