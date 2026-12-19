"""The bot's end-to-end encryption (bridge/e2ee.py, shared with the other
bridges, plus this bridge's glue).

The glue is tested with a stand-in for ``bridge.e2ee.E2EE``: the bot's
sends are encrypted in encrypted rooms only (never a ghost's or a domain
bot's), an encrypted command is decrypted and answered, a decrypted message
is never published, and with encryption off nothing changes and mautrix is
never imported. The module itself is tested with real olm: the bridge's bot
and a user's client, two ``E2EE`` instances with mautrix's memory stores,
against an in-process stand-in homeserver.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from bridge.config import ConfigError, PostgresSection, load_config
from bridge.synapse_client import SynapseClient

REPO = Path(__file__).resolve().parent.parent
BOT = "@bluesky:example.org"
ALICE = "@alice:example.org"
GHOST = "@at_bob.bsky.social:example.org"
DOMAIN_BOT = "@bluesky:example.com"
ROOM = "!enc:example.org"
PLAIN = "!plain:example.org"
DECRYPTED = "decrypted"  # bridge.e2ee.DECRYPTED_FLAG, without importing mautrix

BASE_YAML = """
bridge:
  domain: example.org
  public_base_url: https://pds.example.org
synapse:
  base_url: http://127.0.0.1:8008
  server_name: example.org
appservice:
  registration_path: ./registration.yaml
  id: atproto
  hs_token: hs-secret
  as_token: as-secret
"""
POSTGRES = """
storage:
  backend: postgresql
  postgres:
    dsn: postgresql://bridge:secret@localhost/bridge
"""


def run(coroutine):
    return asyncio.run(coroutine)


def make_config(tmp_path, bridge_extra: str = "", storage: str = ""):
    path = tmp_path / "config.yaml"
    text = BASE_YAML
    if bridge_extra:
        text = text.replace("  public_base_url: https://pds.example.org\n", "  public_base_url: https://pds.example.org\n" + bridge_extra)
    path.write_text(text + storage)
    return load_config(path)


# Encryption off


def test_encryption_off_never_imports_mautrix(tmp_path):
    """With encryption off, starting up doesn't load mautrix (an optional
    dependency) and the bridge behaves as before."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(BASE_YAML)
    code = (
        "import asyncio, sys\n"
        "from types import SimpleNamespace\n"
        "import bridge.server, bridge.appservice_routes, bridge.synapse_client, bridge.notifications\n"
        "import bridge.bridge_settings, bridge.membership\n"
        "from bridge.config import load_config\n"
        "config = load_config(sys.argv[1])\n"
        "app = SimpleNamespace(state=SimpleNamespace(config=config))\n"
        "assert asyncio.run(bridge.server._start_e2ee(app, config)) is None\n"
        "print('mautrix' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", code, str(config_path)], capture_output=True, text=True, cwd=REPO
    )
    assert result.stdout.strip() == "False", result.stdout + result.stderr[-2000:]


def test_config_defaults_and_registration(tmp_path):
    from bridge.appservice import build_registration
    from bridge.notifications import can_encrypt

    config = make_config(tmp_path)
    assert config.bridge.encryption.enabled is False
    assert config.bridge.encryption.pickle_key is None
    assert can_encrypt(config) is False
    registration = build_registration(config)
    for key in ("receive_ephemeral", "de.sorunome.msc2409.push_ephemeral", "org.matrix.msc3202", "io.element.msc4190"):
        assert key not in registration


def test_sqlite_with_encryption_on_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="Postgres"):
        make_config(tmp_path, "  encryption: {enabled: true, pickle_key: k}\n")


def test_missing_pickle_key_is_refused(tmp_path):
    with pytest.raises(ConfigError, match="pickle_key"):
        make_config(tmp_path, "  encryption: {enabled: true}\n", POSTGRES)
    with pytest.raises(ConfigError, match="true or false"):
        make_config(tmp_path, "  encryption: {enabled: yes please, pickle_key: k}\n", POSTGRES)


def test_encryption_on(tmp_path):
    from bridge.appservice import build_registration
    from bridge.bridge_settings import known_settings
    from bridge.notifications import can_encrypt

    config = make_config(
        tmp_path, "  encryption: {enabled: true, pickle_key: secret-pickle, device_display_name: Sky bot}\n", POSTGRES
    )
    settings = config.bridge.encryption
    assert settings.enabled and settings.pickle_key == "secret-pickle" and settings.device_display_name == "Sky bot"
    assert "secret-pickle" not in repr(config)
    assert can_encrypt(config) is True
    registration = build_registration(config)
    assert registration["receive_ephemeral"] is True
    assert registration["de.sorunome.msc2409.push_ephemeral"] is True
    assert registration["org.matrix.msc3202"] is True
    assert registration["io.element.msc4190"] is True
    by_key = {definition.key: definition for definition in known_settings()}
    enabled, pickle_key, name = (by_key[f"bridge.encryption.{field}"] for field in ("enabled", "pickle_key", "device_display_name"))
    assert not enabled.editable and not enabled.sensitive
    assert not pickle_key.editable and pickle_key.sensitive
    assert not name.editable


def test_postgres_url_for_the_crypto_store():
    """asyncpg (the crypto store) takes a URL; psycopg2 (the bridge's own
    tables) takes the libpq form the discrete fields build."""
    assert PostgresSection(dsn="postgresql://a:b@db/x").url_dsn() == "postgresql://a:b@db/x"
    assert PostgresSection(password="p@ss/w").url_dsn() == (
        "postgresql://matrix_appservice_atproto:p%40ss%2Fw@localhost:5432/matrix_appservice_atproto"
    )
    assert PostgresSection(host="/run/postgresql", user="u", database="d").url_dsn() == (
        "postgresql://u@/d?host=%2Frun%2Fpostgresql&port=5432"
    )
    assert PostgresSection(dsn="host=db port=5433 dbname=x user=u password='a b'").url_dsn() == (
        "postgresql://u:a%20b@db:5433/x"
    )


# Sending and fetching (SynapseClient)


class FakeE2EE:
    bot_mxid = BOT

    def __init__(self) -> None:
        self.encrypted = {ROOM}
        self.calls: list[tuple[str, str]] = []
        self.decrypted: dict[str, dict] = {}
        self.transactions: list[dict] = []
        self.last: dict | None = None

    async def encrypt_if_needed(self, room_id, event_type, content):
        self.calls.append((room_id, event_type))
        self.last = content
        if room_id in self.encrypted:
            return "m.room.encrypted", {"algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "C:" + content.get("body", "")}
        return event_type, content

    async def is_encrypted(self, room_id):
        return room_id in self.encrypted

    async def handle_transaction(self, body):
        self.transactions.append(body)

    async def decrypt(self, event):
        return self.decrypted.get(event.get("event_id"))


def _client():
    sent: list[tuple[str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        if request.method == "PUT" and "/send/" in path:
            sent.append((path.split("/send/")[1].split("/")[0], json.loads(request.content), request.url.params.get("user_id")))
            return httpx.Response(200, json={"event_id": "$sent"})
        if "/event/" in path:
            return httpx.Response(200, json={"type": "m.room.encrypted", "sender": BOT, "event_id": "$w", "content": {"ciphertext": "x"}})
        return httpx.Response(200, json={})

    synapse = SynapseClient("http://hs", as_token="as-secret")
    synapse._client = httpx.AsyncClient(base_url="http://hs", transport=httpx.MockTransport(handler))
    synapse.set_domain_bots(BOT, {DOMAIN_BOT: "as-domain"})
    return synapse, sent


def test_bot_sends_unchanged_with_encryption_off():
    synapse, sent = _client()
    run(synapse.send_message_event(ROOM, {"msgtype": "m.text", "body": "x"}, as_user_id=BOT))
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "x"
    assert run(synapse.get_event(ROOM, "$w", as_user_id=BOT))["type"] == "m.room.encrypted"


def test_bot_reply_encrypted_in_encrypted_room_only():
    synapse, sent = _client()
    fake = synapse.e2ee = FakeE2EE()
    run(synapse.send_message_event(ROOM, {"msgtype": "m.notice", "body": "hello"}, as_user_id=BOT))
    assert sent[-1][0] == "m.room.encrypted" and sent[-1][1]["ciphertext"] == "C:hello"
    assert "m.mentions" in fake.last  # added before encrypting
    run(synapse.send_reaction(ROOM, "$e", "👍", as_user_id=BOT))
    assert sent[-1][0] == "m.room.encrypted" and fake.calls[-1] == (ROOM, "m.reaction")
    run(synapse.send_message_event(PLAIN, {"msgtype": "m.notice", "body": "plain"}, as_user_id=BOT))
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "plain"
    calls = len(fake.calls)
    run(synapse.send_message_event(ROOM, {"msgtype": "m.text", "body": "ghost"}, as_user_id=GHOST))
    assert sent[-1][0] == "m.room.message" and sent[-1][2] == GHOST
    # A domain bot has no device: where it acts for the primary bot, nothing is encrypted.
    synapse.set_room_bot(ROOM, DOMAIN_BOT)
    run(synapse.send_message_event(ROOM, {"msgtype": "m.notice", "body": "domain"}, as_user_id=BOT))
    assert sent[-1][0] == "m.room.message" and sent[-1][2] == DOMAIN_BOT
    assert len(fake.calls) == calls


def test_failed_encryption_sends_plaintext():
    synapse, sent = _client()
    fake = synapse.e2ee = FakeE2EE()

    async def boom(*args):
        raise RuntimeError("olm exploded")

    fake.encrypt_if_needed = boom
    run(synapse.send_message_event(ROOM, {"msgtype": "m.notice", "body": "fallback"}, as_user_id=BOT))
    assert sent[-1][0] == "m.room.message" and sent[-1][1]["body"] == "fallback"


def test_fetched_event_decrypted_only_when_asked():
    """A "confirm" replies to the bot's own warning, which is encrypted in
    an encrypted room. Every other fetch (events rebuilt to publish) stays
    encrypted, so nothing from an encrypted room can reach Bluesky."""
    synapse, _sent = _client()
    fake = synapse.e2ee = FakeE2EE()
    fake.decrypted["$w"] = {"type": "m.room.message", "sender": BOT, "event_id": "$w", "content": {"body": "WARNING"}, DECRYPTED: True}
    assert run(synapse.get_event(ROOM, "$w", as_user_id=BOT))["type"] == "m.room.encrypted"
    assert run(synapse.get_event(ROOM, "$w", as_user_id=BOT, decrypt=True))["content"]["body"] == "WARNING"
    assert run(synapse.get_event(ROOM, "$w", as_user_id=GHOST, decrypt=True))["type"] == "m.room.encrypted"


def test_confirm_reads_the_encrypted_warning():
    """The danger-zone confirm path asks for decryption and finds its warning."""
    import bridge.danger as danger

    seen: list[dict] = []

    class Synapse:
        async def get_event(self, room_id, event_id, *, as_user_id, decrypt=False):
            seen.append({"decrypt": decrypt, "as": as_user_id})
            return {"type": "m.room.message", "sender": BOT, "content": {"body": "WARNING"}}

    config = SimpleNamespace(appservice=SimpleNamespace(bot_localpart="bluesky", command_prefix="]", is_other_bot=lambda u: False),
                             synapse=SimpleNamespace(server_name="example.org"), bridge=SimpleNamespace(additional_domains=()))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=config, synapse=Synapse())))
    event = {"type": "m.room.message", "room_id": ROOM, "sender": ALICE, "event_id": "$c",
             "content": {"msgtype": "m.text", "body": "confirm", "m.relates_to": {"m.in_reply_to": {"event_id": "$w"}}}}
    # Not a pending warning: not claimed, but it was read decrypted.
    assert run(danger.maybe_handle_confirmation(request, event)) is False
    assert seen == [{"decrypt": True, "as": BOT}]


# Transactions


class FakeRepository:
    def __init__(self) -> None:
        self.processed: set[str] = set()

    async def has_processed_event(self, event_id):
        return event_id in self.processed

    async def mark_event_processed(self, event_id):
        self.processed.add(event_id)


def _transaction_app(monkeypatch, tmp_path):
    from fastapi import FastAPI

    import bridge.appservice_routes as routes

    normal: list[dict] = []
    commands: list[dict] = []
    confirmations: list[dict] = []

    async def handle_event(request, event):
        normal.append(event)

    async def command(request, event):
        commands.append(event)
        return (event.get("content") or {}).get("body", "").startswith("]")

    async def confirmation(request, event):
        confirmations.append(event)
        return (event.get("content") or {}).get("body") == "confirm"

    monkeypatch.setattr(routes, "handle_event", handle_event)
    monkeypatch.setattr(routes, "maybe_handle_command", command)
    monkeypatch.setattr(routes, "maybe_handle_confirmation", confirmation)
    monkeypatch.setattr(routes, "_in_flight", set())
    app = FastAPI()
    app.include_router(routes.router)
    app.state.config = make_config(tmp_path)
    app.state.repository = FakeRepository()
    app.state.e2ee = None
    return app, routes, normal, commands, confirmations


def _put(app, txn_id, body):
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        return client.put(
            f"/_matrix/app/v1/transactions/{txn_id}", json=body, headers={"Authorization": "Bearer hs-secret"}
        )


def _encrypted(event_id, sender=ALICE):
    return {"type": "m.room.encrypted", "room_id": ROOM, "sender": sender, "event_id": event_id, "content": {"ciphertext": "x"}}


def _decrypted(event_id, body, sender=ALICE):
    return {"type": "m.room.message", "room_id": ROOM, "sender": sender, "event_id": event_id,
            "content": {"msgtype": "m.text", "body": body}, DECRYPTED: True}


def test_transactions_unchanged_with_encryption_off(monkeypatch, tmp_path):
    app, _routes, normal, commands, _ = _transaction_app(monkeypatch, tmp_path)
    assert _put(app, "t1", {"events": [_encrypted("$c1")]}).status_code == 200
    assert [event["event_id"] for event in normal] == ["$c1"] and normal[0]["type"] == "m.room.encrypted"
    assert not commands


def test_encrypted_command_is_answered(monkeypatch, tmp_path):
    app, routes, normal, commands, confirmations = _transaction_app(monkeypatch, tmp_path)
    fake = app.state.e2ee = FakeE2EE()
    fake.decrypted["$c2"] = _decrypted("$c2", "]help")
    fake.decrypted["$c3"] = _decrypted("$c3", "just chatting")
    fake.decrypted["$c4"] = _decrypted("$c4", "confirm")
    fake.decrypted["$c6"] = _decrypted("$c6", "]x", sender=BOT)
    body = {
        "events": [_encrypted("$c2"), _encrypted("$c3"), _encrypted("$c4"), _encrypted("$c5"), _encrypted("$c6", sender=BOT)],
        "de.sorunome.msc2409.to_device": [{"type": "m.room_key"}],
    }
    assert _put(app, "t2", body).status_code == 200
    # Room keys first, so the transaction's own events can be decrypted.
    assert fake.transactions == [body]
    assert any(event["event_id"] == "$c2" and event["content"]["body"] == "]help" for event in commands)
    assert any(event["event_id"] == "$c4" for event in confirmations)
    assert not any(event["event_id"] == "$c4" for event in commands)
    # A decrypted message that isn't for the bot is dropped: never published.
    assert any(event["event_id"] == "$c3" for event in commands)
    assert not any(event.get(DECRYPTED) for event in normal)
    # Undecryptable, or the bot's own echo: the old path, still encrypted.
    assert [event["event_id"] for event in normal] == ["$c5", "$c6"]
    assert all(event["type"] == "m.room.encrypted" for event in normal)
    assert app.state.repository.processed >= {"$c2", "$c3", "$c4", "$c5", "$c6"}

    plain = {"type": "m.room.message", "room_id": PLAIN, "sender": ALICE, "event_id": "$p1", "content": {"body": "a post"}}
    _put(app, "t3", {"events": [plain]})
    assert normal[-1]["event_id"] == "$p1"

    commands.clear()
    normal.clear()
    run(routes.dispatch_late_decrypted(app, _decrypted("$late", "]status")))
    assert [event["event_id"] for event in commands] == ["$late"] and not normal


def _invite_request(tmp_path, *, e2ee):
    sent: list[tuple[str, dict]] = []

    class Synapse:
        async def join_room(self, room_id, *, as_user_id, timeout=None):
            pass

        async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
            return {"algorithm": "m.megolm.v1.aes-sha2"} if event_type == "m.room.encryption" else None

        async def send_message_event(self, room_id, content, *, as_user_id, **kwargs):
            sent.append((room_id, content))
            return "$sent"

    class Repository:
        async def get_notifications_room(self, user):
            return None

        async def get_value(self, key):
            return None

    state = SimpleNamespace(config=make_config(tmp_path), synapse=Synapse(), repository=Repository(), e2ee=e2ee)
    return SimpleNamespace(app=SimpleNamespace(state=state)), sent


def test_encrypted_dm_invite_welcomed_when_the_bot_can_encrypt(tmp_path):
    from bridge.appservice_routes import maybe_accept_invite

    invite = {"type": "m.room.member", "room_id": ROOM, "sender": ALICE, "state_key": BOT, "event_id": "$i",
              "content": {"membership": "invite", "is_direct": True}}
    request, sent = _invite_request(tmp_path, e2ee=None)
    assert run(maybe_accept_invite(request, invite))
    assert "encrypted" in sent[-1][1]["body"]
    request, sent = _invite_request(tmp_path, e2ee=FakeE2EE())
    assert run(maybe_accept_invite(request, invite))
    assert "encrypted" not in sent[-1][1]["body"] and "help" in sent[-1][1]["body"]


# The module itself, with real olm


class FakeHomeserver:
    """Just enough of the Client-Server API for two olm devices."""

    def __init__(self) -> None:
        self.devices: dict[str, dict] = {}
        self.otks: dict[tuple[str, str], dict] = {}
        self.inbox: dict[tuple[str, str], list] = {}
        self.cross: dict[str, dict] = {}
        self.log: list[tuple[str, str, dict]] = []
        self.uploads: dict[tuple[str, str], int] = {}
        self.encrypted = {ROOM}
        self.members = {ROOM: {BOT: "join", ALICE: "join", GHOST: "join"}, PLAIN: {BOT: "join", ALICE: "join"}}
        self.account_data: dict[str, dict] = {}

    async def handle(self, request):
        from aiohttp import web

        path = unquote(request.path)
        query = dict(request.query)
        body = await request.json() if request.can_read_body else None
        self.log.append((request.method, path, query))
        user, device = query.get("user_id"), query.get("org.matrix.msc3202.device_id")
        p = path.replace("/_matrix/client/v3", "").replace("/_matrix/client/r0", "")
        if request.method == "PUT" and p.startswith("/devices/"):
            self.devices.setdefault(user, {}).setdefault(p.split("/")[2], None)
            return web.json_response({})
        if p == "/keys/upload":
            self.uploads[(user, device)] = self.uploads.get((user, device), 0) + 1
            if body.get("device_keys"):
                self.devices.setdefault(user, {})[device] = body["device_keys"]
            self.otks.setdefault((user, device), {}).update(body.get("one_time_keys") or {})
            count = sum(1 for key in self.otks[(user, device)] if key.startswith("signed_curve25519"))
            return web.json_response({"one_time_key_counts": {"signed_curve25519": count}})
        if p == "/keys/query":
            out, cross = {}, {"master_keys": {}, "self_signing_keys": {}, "user_signing_keys": {}}
            for queried in body["device_keys"]:
                out[queried] = {d: keys for d, keys in self.devices.get(queried, {}).items() if keys}
                for usage, keys in self.cross.get(queried, {}).items():
                    cross[f"{usage}_keys"][queried] = keys
            return web.json_response({"device_keys": out, "failures": {}, **cross})
        if p == "/keys/claim":
            claimed: dict = {}
            for claimed_user, devices in body["one_time_keys"].items():
                for claimed_device in devices:
                    pool = self.otks.get((claimed_user, claimed_device)) or {}
                    if pool:
                        key_id = next(iter(pool))
                        claimed.setdefault(claimed_user, {})[claimed_device] = {key_id: pool.pop(key_id)}
            return web.json_response({"one_time_keys": claimed, "failures": {}})
        if request.method == "PUT" and p.startswith("/sendToDevice/"):
            event_type = p.split("/")[2]
            for to_user, devices in body["messages"].items():
                for to_device, content in devices.items():
                    self.inbox.setdefault((to_user, to_device), []).append(
                        {"type": event_type, "sender": user, "content": content, "to_user_id": to_user, "to_device_id": to_device}
                    )
            return web.json_response({})
        if p == "/keys/device_signing/upload":
            self.cross[user] = {"master": body["master_key"], "self_signing": body["self_signing_key"],
                                "user_signing": body["user_signing_key"]}
            return web.json_response({})
        if p == "/keys/signatures/upload":
            for signed_user, devices in body.items():
                for signed_device, signed in devices.items():
                    keys = self.devices.get(signed_user, {}).get(signed_device)
                    if keys:
                        for signer, signatures in signed.get("signatures", {}).items():
                            keys.setdefault("signatures", {}).setdefault(signer, {}).update(signatures)
            return web.json_response({"failures": {}})
        if "/account_data/" in p:
            if request.method == "PUT":
                self.account_data[p] = body
                return web.json_response({})
            if p in self.account_data:
                return web.json_response(self.account_data[p])
            return web.json_response({"errcode": "M_NOT_FOUND"}, status=404)
        if p.startswith("/rooms/"):
            room = p.split("/")[2]
            if p.rstrip("/").endswith("/state/m.room.encryption"):
                if room in self.encrypted:
                    return web.json_response({"algorithm": "m.megolm.v1.aes-sha2"})
                return web.json_response({"errcode": "M_NOT_FOUND", "error": "no"}, status=404)
            if p.endswith("/members"):
                members = self.members.get(room)
                if members is None or members.get(user) != "join":
                    return web.json_response({"errcode": "M_FORBIDDEN", "error": "not in room"}, status=403)
                return web.json_response({"chunk": [
                    {"type": "m.room.member", "room_id": room, "state_key": member, "sender": member, "event_id": f"$m{i}",
                     "origin_server_ts": 1, "content": {"membership": membership}}
                    for i, (member, membership) in enumerate(members.items())
                ]})
        return web.json_response({"errcode": "M_UNRECOGNIZED", "error": path}, status=404)

    def transaction(self, user, device, events=(), extra=None):
        """An appservice transaction carrying ``user``'s device's queued to-device events."""
        return {"events": list(events), "de.sorunome.msc2409.to_device": self.inbox.pop((user, device), []), **(extra or {})}


def _olm_stores():
    pytest.importorskip("olm")
    from mautrix.client.state_store.memory import MemoryStateStore
    from mautrix.crypto.store.memory import MemoryCryptoStore

    class StateStore(MemoryStateStore):
        """mautrix's memory state store plus the one crypto method it lacks."""

        async def find_shared_rooms(self, user_id):
            return [room for room, members in self.members.items() if user_id in members and await self.is_encrypted(room)]

    class CryptoStore(MemoryCryptoStore):
        """mautrix 0.21.2's memory store can't update a known cross-signing
        key (it assigns to a NamedTuple); the Postgres store upserts."""

        async def put_cross_signing_key(self, user_id, usage, key):
            current = self._cross_signing_keys.get(user_id, {}).get(usage)
            if current is None:
                return await super().put_cross_signing_key(user_id, usage, key)
            self._cross_signing_keys[user_id][usage] = current._replace(key=key)

    return lambda mxid: (CryptoStore(mxid, "pickle-" + mxid), StateStore())


def test_real_olm_round_trip():
    make_stores = _olm_stores()
    from aiohttp import web

    from bridge import e2ee as E

    def make(url, mxid, stores):
        return E.E2EE(
            homeserver_url=url, as_token="as-secret", bot_mxid=mxid, server_name="example.org", database_dsn="",
            pickle_key="pickle-" + mxid, device_display_name="Test bot", ghost_user_prefix="@at_",
            crypto_store=stores[0], state_store=stores[1],
        )

    for kwargs in ({"pickle_key": ""}, {"database_dsn": "sqlite:///bridge.db"}):
        with pytest.raises(E.E2EEError):
            E.E2EE(homeserver_url="http://hs", as_token="t", bot_mxid=BOT, server_name="example.org",
                   **{"database_dsn": "postgresql://u@h/db", "pickle_key": "k", **kwargs})

    async def scenario():
        hs = FakeHomeserver()
        server = web.Application()
        server.router.add_route("*", "/{tail:.*}", hs.handle)
        runner = web.AppRunner(server)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        bot_stores = make_stores(BOT)
        bot, alice = make(url, BOT, bot_stores), make(url, ALICE, make_stores(ALICE))
        try:
            await bot.start()
            await alice.start()
            device = bot.device_id
            # MSC4190 device, MSC3202 masquerading, cross-signed.
            assert ("PUT", f"/_matrix/client/v3/devices/{device}", {"user_id": BOT}) in [
                (m, p, {k: v for k, v in q.items() if k == "user_id"}) for m, p, q in hs.log
            ]
            assert await bot_stores[0].get_device_id() == device
            assert any(p.endswith("/keys/upload") and q.get("org.matrix.msc3202.device_id") == device for _m, p, q in hs.log)
            assert bot.cross_signed and "master" in hs.cross[BOT]
            assert len(hs.devices[BOT][device]["signatures"][BOT]) >= 2

            assert await bot.is_encrypted(ROOM) and not await bot.is_encrypted(PLAIN)
            plain = {"msgtype": "m.notice", "body": "hi"}
            assert await bot.encrypt_if_needed(PLAIN, "m.room.message", plain) == ("m.room.message", plain)

            # Alice sends the bot an encrypted command.
            command = {"msgtype": "m.text", "body": "]help", "m.relates_to": {"m.in_reply_to": {"event_id": "$parent"}}}
            event_type, ciphertext = await alice.encrypt_if_needed(ROOM, "m.room.message", dict(command))
            assert event_type == "m.room.encrypted"
            assert not any(GHOST in json.dumps(entry) for entry in hs.log if "/keys/" in entry[1])
            event = {"type": "m.room.encrypted", "room_id": ROOM, "sender": ALICE, "event_id": "$cmd",
                     "origin_server_ts": 1, "content": ciphertext, "unsigned": {}}
            uploads = hs.uploads.get((BOT, device), 0)
            body = hs.transaction(BOT, device, [event], {
                "org.matrix.msc3202.device_one_time_keys_count": {
                    BOT: {device: {"signed_curve25519": 0}, "MASTERKEYPSEUDO": {"signed_curve25519": 0}},
                    ALICE: {alice.device_id: {"signed_curve25519": 0}},
                },
                "org.matrix.msc3202.device_lists": {"changed": [], "left": []},
            })
            assert body["de.sorunome.msc2409.to_device"]  # the room key
            body["de.sorunome.msc2409.to_device"].append(
                {"type": "m.room.encrypted", "sender": ALICE, "content": {}, "to_user_id": GHOST, "to_device_id": "X"}
            )
            await bot.handle_transaction(body)
            assert hs.uploads.get((BOT, device), 0) > uploads  # low count for the bot's device: refilled

            # OTK counts for other devices and other users are ignored.
            uploads = hs.uploads.get((BOT, device), 0)
            alice_uploads = hs.uploads.get((ALICE, alice.device_id), 0)
            await bot.handle_transaction({"events": [], "org.matrix.msc3202.device_one_time_keys_count": {
                BOT: {"OTHERDEVICE": {"signed_curve25519": 0}}, ALICE: {alice.device_id: {"signed_curve25519": 0}},
            }})
            assert hs.uploads.get((BOT, device), 0) == uploads
            assert hs.uploads.get((ALICE, alice.device_id), 0) == alice_uploads

            decrypted = await bot.decrypt(event)
            assert decrypted is not None
            assert decrypted["type"] == "m.room.message" and decrypted["sender"] == ALICE and decrypted["room_id"] == ROOM
            assert decrypted["event_id"] == "$cmd" and decrypted[E.DECRYPTED_FLAG] is True
            assert decrypted["content"]["body"] == "]help"
            assert decrypted["content"]["m.relates_to"] == command["m.relates_to"]

            # The bot's encrypted answer, readable by Alice and not shared with the ghost.
            reply = {"msgtype": "m.notice", "body": "Here's what I can do"}
            event_type, reply_ciphertext = await bot.encrypt_if_needed(ROOM, "m.room.message", reply)
            assert event_type == "m.room.encrypted" and "ciphertext" in reply_ciphertext
            assert not any(user == GHOST for user, _device in hs.inbox)
            await alice.handle_transaction(hs.transaction(ALICE, alice.device_id))
            back = await alice.decrypt({"type": "m.room.encrypted", "room_id": ROOM, "sender": BOT, "event_id": "$reply",
                                        "origin_server_ts": 2, "content": reply_ciphertext, "unsigned": {}})
            assert back is not None and back["content"]["body"] == "Here's what I can do"

            # A room the bot isn't in: not decrypted.
            hs.members["!ghostonly:example.org"] = {GHOST: "join", ALICE: "join"}
            assert await bot.decrypt({**event, "room_id": "!ghostonly:example.org", "event_id": "$g"}) is None

            # Restart: the same device again.
            await bot.stop()
            bot = make(url, BOT, bot_stores)
            await bot.start()
            assert bot.device_id == device and bot.cross_signed
        finally:
            await bot.stop()
            await alice.stop()
            await runner.cleanup()

    run(scenario())
