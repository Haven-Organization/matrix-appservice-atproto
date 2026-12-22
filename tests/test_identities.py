"""Several identities per Matrix user, third-party grants, and handles on
additional domains (bridge.identities, bridge.third_party, bridge.grants,
bridge.domains), against an in-memory database and a stand-in homeserver.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from bridge import commands, danger
from bridge.atproto.firehose import Firehose
from bridge.atproto.handles import Rejection, RejectionKind
from bridge.atproto.routes import router as atproto_router
from bridge.config import load_config
from bridge.domains import AdditionalLabelHosts, build_handle_domains
from bridge.handle_provisioning import HandleRejected, claim_handle_for_user
from bridge.pds import Pds
from bridge.record_sources import RecordSources
from bridge.repository import Account
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.third_party import may_use_bridge
from tests.test_bridge_settings import BASE_YAML

ADMIN = "@admin:example.org"
ALICE = "@alice:example.org"
CAROL = "@carol:example.com"  # a homeserver with an additional domain
DAVE = "@dave:matrix.org"  # another homeserver
ROOM = "!commands:example.org"

ADDITIONAL = """
  additional_domains:
    - domain: example.com
      public_base_url: https://bridge.example.com
"""


def run(coroutine):
    return asyncio.run(coroutine)


def make_config(tmp_path, extra: str = ""):
    text = BASE_YAML.replace("  admin_token: operator-secret", f"  admin_token: operator-secret\n  admins: ['{ADMIN}']" + ADDITIONAL)
    path = tmp_path / "config.yaml"
    path.write_text(text + extra)
    return load_config(path)


def account(did: str, user: str, label: str, created_at: str, room: str | None = None) -> Account:
    return Account(
        did=did, matrix_user_id=user, label=label, signing_key_hex="00" * 32, genesis_operation="{}",
        plc_registered=True, active=True, rev="", commit_cid="", commit_block=b"", data_cid="",
        created_at=created_at, profile_room_id=room,
    )


# -- handles on several domains ---------------------------------------------------------------


def test_handle_domains(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    assert policy.domains == ["example.org", "example.com"]
    # A local user, a user of the additional domain's homeserver, and a
    # user of another homeserver.
    assert policy.default_label(ALICE) == "alice"
    assert policy.default_label("@Carol_X:example.com") == "carol-x@example.com"
    assert policy.default_label(DAVE) == "dave--matrix-org"
    assert policy.handle_for_label("carol@example.com") == "carol.example.com"
    assert policy.handle_for_label("dave--matrix-org") == "dave--matrix-org.example.org"
    assert policy.label_for_host("carol.example.com") == "carol@example.com"
    assert policy.label_for_host("alice.example.org:443") == "alice"
    assert policy.label_for_host("a.b.example.com") is None
    # What people type, as a stored label.
    assert policy.requested_label(ALICE, "Work") == "work"
    assert policy.requested_label(ALICE, "@work.example.org") == "work"
    assert policy.requested_label(ALICE, "work.example.com") is None
    assert policy.requested_label(CAROL, "work") == "work@example.com"
    assert policy.requested_label(CAROL, "work.example.com") == "work@example.com"
    assert policy.requested_label(DAVE, "work") == "work--matrix-org"
    assert policy.requested_label(DAVE, "work--matrix-org.example.org") == "work--matrix-org"


def test_whose_labels(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    assert policy.namespace_problem(ALICE, "alice") is None
    # Only third parties' labels have "--" in them, so a local user can
    # never take one, nor a third party a local user's.
    assert policy.namespace_problem(ALICE, "dave--matrix-org").kind is RejectionKind.INVALID
    assert policy.namespace_problem(DAVE, "dave").kind is RejectionKind.INVALID
    assert policy.namespace_problem(DAVE, "x--y--matrix-org").kind is RejectionKind.INVALID
    assert policy.namespace_problem(DAVE, "dave--matrix-org") is None
    # Each user's handles are on their own domain.
    assert policy.namespace_problem(CAROL, "carol").kind is RejectionKind.INVALID
    assert policy.namespace_problem(ALICE, "alice@example.com").kind is RejectionKind.INVALID
    assert policy.namespace_problem(CAROL, "carol@example.com") is None
    # Each domain keeps the labels the bridge's own addresses occupy.
    assert policy.check("bridge@example.com").kind is RejectionKind.RESERVED
    assert policy.check("pds").kind is RejectionKind.RESERVED
    assert policy.check("carol@example.com") is None
    assert policy.check("x@example.net").kind is RejectionKind.INVALID


def test_a_reserved_name_is_its_matrix_users_own(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    root = policy.matrix_user_for_label("root")
    assert policy.check("root").kind is RejectionKind.RESERVED
    assert policy.check("root", ALICE).kind is RejectionKind.RESERVED
    assert policy.check("root", root) is None
    assert policy.check("root@example.com", policy.matrix_user_for_label("root@example.com")) is None
    # Not someone else's name on another domain, nor the bridge's own labels.
    assert policy.check("root@example.com", root).kind is RejectionKind.RESERVED
    assert policy.check("pds", policy.matrix_user_for_label("pds")).kind is RejectionKind.RESERVED


def test_label_hosts_of_an_additional_domain_only_resolve_handles(tmp_path):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    run(repository.claim_handle("carol@example.com", CAROL))
    run(repository.set_handle_did("carol@example.com", "did:plc:carol"))
    run(repository.claim_handle("carol", ALICE))
    run(repository.set_handle_did("carol", "did:plc:alice"))
    app = FastAPI()
    app.include_router(atproto_router)

    @app.get("/xrpc/com.atproto.server.describeServer")
    async def describe():
        return PlainTextResponse("primary")

    app.state.config = config
    app.state.repository = repository
    app.state.handle_policy = build_handle_domains(config)
    app.state.handle_prober = None
    app.add_middleware(AdditionalLabelHosts)
    client = TestClient(app)

    def get(path, host):
        return client.get(path, headers={"host": host})

    assert get("/.well-known/atproto-did", "carol.example.com").text == "did:plc:carol"
    assert get("/.well-known/atproto-did", "carol.example.org").text == "did:plc:alice"
    assert get("/.well-known/atproto-did", "nobody.example.com").status_code == 404
    for host in ("carol.example.com", "example.com"):
        assert get("/xrpc/com.atproto.server.describeServer", host).status_code == 404
    assert get("/xrpc/com.atproto.server.describeServer", "carol.example.org").text == "primary"
    assert get("/xrpc/com.atproto.server.describeServer", "pds.example.org").text == "primary"
    # The additional domain's own address is AdditionalDomainHosts's to keep.
    assert get("/xrpc/com.atproto.server.describeServer", "bridge.example.com").text == "primary"


def test_a_domain_itself_as_a_handle(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    assert policy.requested_label(CAROL, "example.com") == "_@example.com"
    assert policy.requested_label(ADMIN, "example.org") == "_"
    assert policy.requested_label(ADMIN, "@Example.org.") == "_"
    assert policy.handle_for_label("_@example.com") == "example.com"
    assert policy.handle_for_label("_") == "example.org"
    assert policy.label_for_host("example.com") == "_@example.com"
    assert policy.label_for_host("EXAMPLE.org:443") == "_"
    assert policy.label_for_host("carol.example.com") == "carol@example.com"
    # Nobody's Matrix name, and only on the user's own domain.
    assert policy.matrix_user_for_label("_@example.com") is None
    assert policy.namespace_problem(CAROL, "_@example.com") is None
    assert policy.namespace_problem(ALICE, "_@example.com").kind is RejectionKind.INVALID
    assert policy.check("_@example.com", CAROL) is None  # who may have it is decided at the claim


def test_only_the_gate_hands_out_a_domain_handle(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    repository = SqliteBridgeRepository(":memory:")

    async def admins_only(mxid):
        return None if mxid == ADMIN else Rejection(RejectionKind.RESERVED, "Only a bridge admin can.")

    async def scenario():
        with pytest.raises(HandleRejected) as refused:
            await claim_handle_for_user(repository, policy, None, matrix_user_id=ADMIN, label="_")
        assert "can't be a handle" in refused.value.rejection.message
        with pytest.raises(HandleRejected) as refused:
            await claim_handle_for_user(
                repository, policy, None, matrix_user_id="@bob:example.org", label="_", domain_handle=admins_only
            )
        assert "bridge admin" in refused.value.rejection.message
        claim = await claim_handle_for_user(repository, policy, None, matrix_user_id=ADMIN, label="_", domain_handle=admins_only)
        assert claim.label == "_" and policy.handle_for_label(claim.label) == "example.org"

    run(scenario())


def test_domain_handle_problem_follows_the_setting(tmp_path):
    from bridge.handle_provisioning import domain_handle_problem

    async def never_server_admin(mxid):
        return False

    for setting, admin_ok in (("admins", True), ("off", False)):
        config = make_config(tmp_path, f"handles:\n  domain_handles: {setting}\n")
        app = SimpleNamespace(state=SimpleNamespace(config=config, synapse=SimpleNamespace(is_server_admin=never_server_admin)))
        assert (run(domain_handle_problem(app, ADMIN)) is None) is admin_ok
        assert run(domain_handle_problem(app, ALICE)) is not None
    with pytest.raises(Exception, match="domain_handles"):
        make_config(tmp_path, "handles:\n  domain_handles: anyone\n")


def test_claims_several_per_user(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        first = await claim_handle_for_user(repository, policy, None, matrix_user_id=ALICE)
        second = await claim_handle_for_user(repository, policy, None, matrix_user_id=ALICE, label="work")
        again = await claim_handle_for_user(repository, policy, None, matrix_user_id=ALICE, label="work")
        assert (first.label, second.label, again) == ("alice", "work", second)
        with pytest.raises(HandleRejected) as taken:
            await claim_handle_for_user(repository, policy, None, matrix_user_id="@bob:example.org", label="work")
        assert taken.value.rejection.kind is RejectionKind.TAKEN
        with pytest.raises(HandleRejected) as wrong:
            await claim_handle_for_user(repository, policy, None, matrix_user_id=DAVE, label="dave")
        assert wrong.value.rejection.kind is RejectionKind.INVALID
        assert (await claim_handle_for_user(repository, policy, None, matrix_user_id=CAROL)).label == "carol@example.com"

    run(scenario())


# -- the repository -------------------------------------------------------------------------------


def test_active_account_and_deleting_one(tmp_path):
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        assert await repository.get_account_for_user(ALICE) is None
        await repository.create_account(account("did:plc:b", ALICE, "work", "2026-12-02"))
        await repository.create_account(account("did:plc:a", ALICE, "alice", "2026-12-01"))
        await repository.create_account(account("did:plc:c", "@bob:example.org", "bob", "2026-12-01"))
        assert [a.did for a in await repository.list_accounts_for_user(ALICE)] == ["did:plc:a", "did:plc:b"]
        # Their first, until they choose.
        assert (await repository.get_account_for_user(ALICE)).did == "did:plc:a"
        await repository.set_user_space(ALICE, "!space:example.org")
        await repository.set_active_did(ALICE, "did:plc:b")
        assert (await repository.get_account_for_user(ALICE)).did == "did:plc:b"
        assert await repository.get_user_space(ALICE) == "!space:example.org"
        # Deleting one keeps the user's rooms for the others, and the
        # first is active again.
        await repository.delete_account("did:plc:b")
        assert await repository.get_active_did(ALICE) is None
        assert (await repository.get_account_for_user(ALICE)).did == "did:plc:a"
        assert await repository.get_user_space(ALICE) == "!space:example.org"
        await repository.delete_account("did:plc:a")
        assert await repository.get_user_space(ALICE) is None
        assert (await repository.get_account_for_user("@bob:example.org")).did == "did:plc:c"

    run(scenario())


def test_grants():
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        tier = repository.resolve_third_party_tier
        assert await tier(mxid=DAVE, homeserver="matrix.org") is None
        await repository.add_third_party_allow("homeserver", "matrix.org", "full", granted_by=ADMIN, now="t")
        assert await tier(mxid=DAVE, homeserver="matrix.org") == "full"
        # A ban of one user beats their homeserver's grant.
        await repository.set_third_party_ban(DAVE, granted_by=ADMIN, now="t")
        assert await tier(mxid=DAVE, homeserver="matrix.org") is None
        assert await tier(mxid="@erin:matrix.org", homeserver="matrix.org") == "full"
        await repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t")
        await repository.remove_third_party_allow("homeserver", "matrix.org")
        assert await tier(mxid=DAVE, homeserver="matrix.org") == "full"
        assert await tier(mxid="@erin:matrix.org", homeserver="matrix.org") is None
        assert [(g.rule_type, g.value, g.tier) for g in await repository.list_third_party_allows()] == [
            ("mxid", DAVE, "full"),
        ]

    run(scenario())


_OLD_SCHEMA = """
CREATE TABLE handle_claims (
    label TEXT PRIMARY KEY,
    matrix_user_id TEXT NOT NULL UNIQUE,
    did TEXT UNIQUE,
    claimed_at TEXT NOT NULL
);
CREATE TABLE accounts (
    did TEXT PRIMARY KEY,
    matrix_user_id TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL UNIQUE,
    signing_key_hex TEXT NOT NULL,
    genesis_operation TEXT NOT NULL,
    plc_registered INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    rev TEXT NOT NULL,
    commit_cid TEXT NOT NULL,
    commit_block BLOB NOT NULL,
    data_cid TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE user_rooms (
    matrix_user_id TEXT PRIMARY KEY,
    space_room_id TEXT,
    notifications_room_id TEXT
);
INSERT INTO handle_claims VALUES ('alice', '@alice:example.org', 'did:plc:a', '2026-01-01');
INSERT INTO accounts VALUES ('did:plc:a', '@alice:example.org', 'alice', '00', '{}', 1, 1, 'r', 'c', x'0102', 'd', '2026-01-01');
INSERT INTO user_rooms VALUES ('@alice:example.org', '!space:example.org', '!notes:example.org');
"""


def test_an_older_database_lets_users_have_several_accounts(tmp_path):
    """A database from when a Matrix user could have one account: its
    UNIQUE on matrix_user_id is dropped on startup, the rows kept, and
    every other constraint with them."""
    path = tmp_path / "bridge.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(_OLD_SCHEMA)
    for _ in range(2):  # and starting again changes nothing
        repository = SqliteBridgeRepository(path)
        run(repository.set_profile_room("did:plc:a", "!profile:example.org"))
        alice = run(repository.get_account_for_user(ALICE))
        assert (alice.label, alice.commit_block, alice.profile_room_id) == ("alice", b"\x01\x02", "!profile:example.org")
        assert run(repository.get_user_space(ALICE)) == "!space:example.org"
        assert run(repository.get_active_did(ALICE)) is None
        run(repository.close())

    repository = SqliteBridgeRepository(path)
    run(repository.create_account(account("did:plc:b", ALICE, "work", "2026-12-01")))
    assert run(repository.claim_handle("work", ALICE)) is not None
    assert [a.did for a in run(repository.list_accounts_for_user(ALICE))] == ["did:plc:a", "did:plc:b"]
    # Labels, DIDs and Profile Rooms are still one each.
    with pytest.raises(sqlite3.IntegrityError):
        run(repository.create_account(account("did:plc:c", "@bob:example.org", "work", "2026-12-01")))
    with pytest.raises(sqlite3.IntegrityError):
        run(repository.create_account(account("did:plc:a", "@bob:example.org", "bob", "2026-12-01")))
    run(repository.create_account(account("did:plc:d", "@bob:example.org", "bob", "2026-12-01")))
    with pytest.raises(sqlite3.IntegrityError):
        run(repository.set_profile_room("did:plc:d", "!profile:example.org"))
    assert run(repository.claim_handle("alice", "@bob:example.org")) is None
    run(repository.close())


def test_postgres_drops_the_constraint_it_finds():
    from bridge.postgres_repository import drop_unique_user

    class Cursor:
        def __init__(self, names):
            self.names, self.executed = names, []

        def execute(self, statement, params=None):
            self.executed.append((statement, params))

        def fetchall(self):
            return [(name,) for name in self.names]

    cursor = Cursor(["accounts_matrix_user_id_key"])
    assert drop_unique_user(cursor, "accounts") == ["accounts_matrix_user_id_key"]
    (lookup, params), (drop, _) = cursor.executed
    assert params == ("accounts", "matrix_user_id") and "pg_constraint" in lookup
    assert drop.as_string is not None  # a composed statement, quoted by psycopg2
    nothing = Cursor([])
    assert drop_unique_user(nothing, "accounts") == [] and len(nothing.executed) == 1


# -- commands ----------------------------------------------------------------------------------


class FakeSynapse:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []
        self.kicked: list[tuple[str, str]] = []
        self.rooms = 0

    async def send_message_event(self, room_id, content, *, as_user_id):
        self.sent.append((room_id, content))
        return f"$event{len(self.sent)}"

    async def get_event(self, room_id, event_id, *, as_user_id, decrypt=False):
        number = int(event_id.removeprefix("$event"))
        return {"sender": "@bluesky:example.org", "content": self.sent[number - 1][1]}

    async def is_server_admin(self, user_id):
        return False

    async def get_profile(self, user_id):
        return {"displayname": user_id[1:].split(":")[0].title()}

    async def create_room(self, **kwargs):
        self.rooms += 1
        return f"!room{self.rooms}:example.org"

    async def send_state_event(self, *args, **kwargs):
        return "$state"

    async def get_room_state(self, *args, **kwargs):
        return None

    async def get_full_state(self, *args, **kwargs):
        return []

    async def invite_user(self, *args, **kwargs):
        pass

    async def kick_user(self, room_id, user_id, *, as_user_id, reason=""):
        self.kicked.append((room_id, user_id))


class FakeResponse:
    status_code = 200
    text = ""


class FakeHttp:
    async def post(self, url, json=None):
        return FakeResponse()


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    synapse = FakeSynapse()
    policy = build_handle_domains(config)
    app = FastAPI()
    app.state.config = config
    app.state.repository = repository
    app.state.synapse = synapse
    app.state.handle_policy = policy
    app.state.jetstream = SimpleNamespace(refresh=lambda: None)
    app.state.pds = Pds(
        repository=repository, firehose=Firehose(repository), sources=RecordSources(), handle_policy=policy,
        handle_prober=None, http_client=FakeHttp(), public_base_url=config.bridge.public_base_url,
        plc_directory="https://plc.example.org", relays=[],
    )

    async def noop(*args, **kwargs):
        return None

    async def make_room(app, account, **kwargs):
        room = await app.state.synapse.create_room()
        await app.state.repository.set_profile_room(account.did, room)
        return await app.state.repository.get_account(account.did)

    for name in ("ensure_user_rooms", "ensure_declaration"):
        monkeypatch.setattr(commands, name, noop)
    monkeypatch.setattr(commands, "create_profile_room", make_room)
    request = SimpleNamespace(app=app)

    def say(sender, text, room=ROOM, reply_to=None):
        content = {"msgtype": "m.text", "body": text}
        if reply_to:
            content["m.relates_to"] = {"m.in_reply_to": {"event_id": reply_to}}
        event = {"type": "m.room.message", "sender": sender, "room_id": room, "event_id": "$x", "content": content}
        before = len(synapse.sent)
        if text.strip().lower() == "confirm":
            assert run(danger.maybe_handle_confirmation(request, event))
        else:
            assert run(commands.maybe_handle_command(request, event))
        return "\n".join(content["body"] for _room, content in synapse.sent[before:])

    return SimpleNamespace(app=app, config=config, repository=repository, synapse=synapse, say=say)


def test_several_identities_and_switching(env):
    assert "Run \"]create profile\" first" in env.say(ALICE, "]id")
    assert "Created your Bluesky identity alice.example.org" in env.say(ALICE, "]create profile")
    created = env.say(ALICE, "]create profile Work")
    assert "Created your Bluesky identity work.example.org" in created
    assert "Your active identity is still alice.example.org" in created
    # Bare, as before: the default identity again, re-invited.
    assert "already set up as alice.example.org" in env.say(ALICE, "]create profile")
    assert env.say(ALICE, "]id") == (
        "Your Bluesky identities:\n1. alice.example.org (active)\n2. work.example.org\n"
        'Switch with "]id <number|handle>".'
    )
    assert env.say(ALICE, "]id work") == "Active identity is now work.example.org."
    assert "2. work.example.org (active)" in env.say(ALICE, "]id list")
    assert env.say(ALICE, "]id 1") == "Active identity is now alice.example.org."
    assert 'No identity matching "3"' in env.say(ALICE, "]id 3")
    # Inside an identity's own Profile Room, that identity acts.
    work = run(env.repository.get_account_for_label("work"))
    assert "Handle: work.example.org" in env.say(ALICE, "]status", room=work.profile_room_id)
    assert "Handle: alice.example.org" in env.say(ALICE, "]status")
    assert "Can't create your Bluesky identity" in env.say(ALICE, "]create profile dave--matrix-org")
    assert "Your handles are always on example.org" in env.say(ALICE, "]create profile x.example.com")


def test_identity_limit(env):
    env.app.state.config = dataclasses.replace(
        env.config, bridge=dataclasses.replace(env.config.bridge, max_identities_per_user=2)
    )
    env.say(ALICE, "]create profile")
    env.say(ALICE, "]create profile two")
    assert "You already have 2 Bluesky identities" in env.say(ALICE, "]create profile three")
    # Ones they have are still re-joined, and admins are never held to it.
    assert "already set up as two.example.org" in env.say(ALICE, "]create profile two")
    for name in ("one", "two-a", "three-a"):
        assert "Created your Bluesky identity" in env.say(ADMIN, f"]create profile {name}")


def test_third_parties_need_a_grant(env):
    assert "only available to users on example.org" in env.say(DAVE, "]create profile")
    assert "Only a bridge admin" in env.say(ALICE, "]allow mxid @dave:matrix.org")
    assert env.say(ADMIN, "]allow mxid @dave:matrix.org") == "Allowed @dave:matrix.org to use this bridge."
    assert run(may_use_bridge(env.app, DAVE))
    assert "Created your Bluesky identity dave--matrix-org.example.org" in env.say(DAVE, "]create profile")
    assert "Created your Bluesky identity home--matrix-org.example.org" in env.say(DAVE, "]create profile home")
    # Users of the additional domain's homeserver are on that domain.
    env.say(ADMIN, "]allow mxid @carol:example.com full")
    assert "Created your Bluesky identity carol.example.com" in env.say(CAROL, "]create profile")
    # The switch, a ban, and deleting is always their own to do.
    env.app.state.config = dataclasses.replace(env.config, bridge=dataclasses.replace(env.config.bridge, third_party_access=False))
    assert env.say(DAVE, "]id") == "Third-party access is currently disabled."
    env.app.state.config = env.config
    assert "Banned @dave:matrix.org" in env.say(ADMIN, "]disallow mxid @dave:matrix.org")
    assert "only available to users on example.org" in env.say(DAVE, "]id")
    assert "permanently delete your Bluesky identity (dave--matrix-org.example.org)" in env.say(DAVE, "]delete profile")
    assert not run(may_use_bridge(env.app, DAVE))


def test_a_homeserver_grant_needs_a_confirm(env):
    warning = env.say(ADMIN, "]allow homeserver Matrix.org")
    assert "EVERY user on matrix.org" in warning
    assert not run(may_use_bridge(env.app, DAVE))
    event_id = f"$event{len(env.synapse.sent)}"
    assert env.say(ALICE, "confirm", reply_to=event_id) == ""  # only whoever was warned
    assert env.say(ADMIN, "confirm", reply_to=event_id) == "Allowed every user on matrix.org to use this bridge."
    assert run(may_use_bridge(env.app, DAVE))
    listed = env.say(ADMIN, "]allowed")
    assert "Third-party access is on." in listed and "- matrix.org: full (by @admin:example.org)" in listed
    assert "Removed the homeserver grant for matrix.org" in env.say(ADMIN, "]disallow homeserver matrix.org")
    assert not run(may_use_bridge(env.app, DAVE))
    assert "No third-party access grants" in env.say(ADMIN, "]allowed")


def test_deleting_one_identity_keeps_the_others(env):
    env.say(ALICE, "]create profile")
    env.say(ALICE, "]create profile work")
    run(env.repository.set_user_space(ALICE, "!space:example.org"))
    work = run(env.repository.get_account_for_label("work"))
    warning = env.say(ALICE, "]delete profile", room=work.profile_room_id)
    assert "(work.example.org)" in warning and "Your other identities" in warning
    event_id = f"$event{len(env.synapse.sent)}"
    assert env.say(ALICE, "confirm", room=work.profile_room_id, reply_to=event_id) == "Deleted. work.example.org no longer exists."
    assert [a.label for a in run(env.repository.list_accounts_for_user(ALICE))] == ["alice"]
    assert run(env.repository.get_user_space(ALICE)) == "!space:example.org"
    assert ("!space:example.org", ALICE) not in env.synapse.kicked
    assert run(env.repository.get_handle_claim("work")) is None


def test_describe_server_lists_the_domains_of_its_address(tmp_path):
    from bridge.atproto.xrpc import router as xrpc_router

    config = make_config(tmp_path)
    app = FastAPI()
    app.include_router(xrpc_router)
    app.state.config = config
    app.state.handle_policy = build_handle_domains(config)
    client = TestClient(app)
    answer = client.get("/xrpc/com.atproto.server.describeServer", headers={"host": "pds.example.org"}).json()
    assert answer["availableUserDomains"] == [".example.org"]
    # The additional domain's own address is the PDS of its accounts.
    answer = client.get("/xrpc/com.atproto.server.describeServer", headers={"host": "bridge.example.com"}).json()
    assert answer["availableUserDomains"] == [".example.com"]


def test_a_command_in_a_thread_is_answered_there(env):
    content = {"msgtype": "m.text", "body": "]id", "m.relates_to": {
        "rel_type": "m.thread", "event_id": "$root", "is_falling_back": True, "m.in_reply_to": {"event_id": "$root"}}}
    event = {"type": "m.room.message", "sender": ALICE, "room_id": ROOM, "event_id": "$command", "content": content}
    before = len(env.synapse.sent)
    assert run(commands.maybe_handle_command(SimpleNamespace(app=env.app), event))
    answers = [sent for _room, sent in env.synapse.sent[before:]]
    assert answers and all(sent["m.relates_to"] == {"rel_type": "m.thread", "event_id": "$root", "is_falling_back": True,
                                                    "m.in_reply_to": {"event_id": "$command"}} for sent in answers)
    # Outside a thread, as before.
    before = len(env.synapse.sent)
    env.say(ALICE, "]id")
    assert all("m.relates_to" not in sent for _room, sent in env.synapse.sent[before:])


def test_the_widget_offers_the_domain_to_whom_may_take_it(tmp_path):
    from bridge.widget import _domain_handle_offer

    async def never_server_admin(mxid):
        return False

    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    app = SimpleNamespace(state=SimpleNamespace(
        config=config, handle_policy=build_handle_domains(config), repository=repository,
        synapse=SimpleNamespace(is_server_admin=never_server_admin),
    ))
    assert run(_domain_handle_offer(app, ADMIN)) == "example.org"
    assert run(_domain_handle_offer(app, ALICE)) is None
    run(repository.claim_handle("_", ADMIN))
    assert run(_domain_handle_offer(app, ADMIN)) is None
