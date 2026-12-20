"""External post counts (bridge.post_counts): what gets stored, when it
is skipped, the cooldown with its one delayed refresh, and the off switch.
Against a fake Synapse and a fake AppView fetch.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import bridge.post_counts as post_counts
from bridge.post_counts import COUNTS_EVENT_TYPE

URI = "at://did:plc:remote/app.bsky.feed.post/3abc"
LOCAL_URI = "at://did:plc:local/app.bsky.feed.post/3def"
PREFIX = "@at_"
GHOST = "@at_remote.example:example.org"
BOT = "@bluesky:example.org"


def run(coroutine):
    return asyncio.run(coroutine)


class FakeSynapse:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.reactions: list[dict] = []
        self.state: dict[tuple[str, str], dict] = {}
        self.state_senders: list[tuple[str, str]] = []
        self.creator = BOT

    async def get_relations(self, room_id, event_id, rel_type, *, as_user_id, limit=100):
        assert rel_type == "m.annotation"
        return [r for r in self.reactions if r["content"]["m.relates_to"]["event_id"] == event_id]

    async def latest_relation(self, room_id, event_id, rel_type, event_type, *, as_user_id):
        mine = [e for e in self.sent if e["content"]["m.relates_to"]["event_id"] == event_id]
        return mine[-1] if mine else None

    async def get_full_state(self, room_id, *, as_user_id):
        return [
            {"type": t, "state_key": "", "sender": self.creator if t == "m.room.create" else BOT, "content": dict(c)}
            for (r, t), c in self.state.items()
            if r == room_id
        ]

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        self.state[(room_id, event_type)] = content
        self.state_senders.append((event_type, as_user_id))
        return "$state"

    async def send_message_event(self, room_id, content, *, as_user_id, event_type="m.room.message", ts=None):
        assert event_type == COUNTS_EVENT_TYPE
        self.sent.append({"type": event_type, "sender": as_user_id, "room_id": room_id, "content": content})
        return f"$counts{len(self.sent)}"


class FakeRepository:
    def __init__(self) -> None:
        # Matrix user -> [(collection, subject uri)] of their account's
        # like and repost records.
        self.records: dict[str, list[tuple[str, str]]] = {}
        # Local accounts: DID -> Matrix user.
        self.accounts: dict[str, str] = {}
        # (did, subject uri) of repost records made from a Matrix event.
        self.matrix_reposts: list[tuple[str, str]] = []
        # at:// URIs of mirrored repost cards, by the CID of what they show.
        self.cards: dict[str, list[str]] = {}

    async def list_accounts_for_user(self, matrix_user_id):
        return [SimpleNamespace(did=matrix_user_id)] if matrix_user_id in self.records else []

    async def list_records(self, did):
        return [
            SimpleNamespace(collection=c, source=json.dumps({"record": {"subject": {"uri": u}}}))
            for c, u in self.records.get(did, [])
        ]

    async def get_account(self, did):
        if did in self.accounts:
            return SimpleNamespace(matrix_user_id=self.accounts[did])
        return object() if did == "did:plc:local" else None

    async def get_mirrored_post(self, uri):
        if uri in (URI, LOCAL_URI):
            return SimpleNamespace(room_id="!room:example.org", event_ids=["$post", "$part2"], cid="bafypost")
        return None

    async def list_mirrored_repost_uris(self, cid):
        return list(self.cards.get(cid, []))

    async def list_matrix_made_repost_sources(self):
        return [(did, json.dumps({"record": {"subject": {"uri": u}}})) for did, u in self.matrix_reposts]


@pytest.fixture
def app(monkeypatch):
    post_counts._last_refresh.clear()
    post_counts._waiting.clear()
    config = SimpleNamespace(
        bridge=SimpleNamespace(post_counts=True, post_counts_refresh_seconds=300, set_msc4501_relates_to=True),
        appservice=SimpleNamespace(bot_localpart="bluesky", user_prefix="bsky_"),
        synapse=SimpleNamespace(server_name="example.org"),
    )
    app = SimpleNamespace(state=SimpleNamespace(config=config, synapse=FakeSynapse(), repository=FakeRepository()))
    app.fetched = []
    app.answers = []

    async def fetch(app_, uri):
        app.fetched.append(uri)
        return app.answers.pop(0) if app.answers else None

    monkeypatch.setattr(post_counts, "fetch_counts", fetch)
    return app


def test_stores_only_counts_worth_keeping(app):
    app.answers = [
        {"likes": 0, "reposts": 0},  # nothing to count: nothing stored
        {"likes": 3, "reposts": 1, "replies": 0, "quotes": 0},
        {"likes": 3, "reposts": 1, "replies": 0, "quotes": 0},  # unchanged: skipped
        {"likes": 0, "reposts": 0, "replies": 0, "quotes": 0},  # back to zero: stored over the old one
    ]
    sent = app.state.synapse.sent
    run(post_counts._refresh(app, URI, interaction=True))
    assert sent == []
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(sent) == 1
    content = sent[0]["content"]
    assert sent[0]["sender"] == BOT
    assert {k: content[k] for k in ("likes", "reposts", "replies", "quotes")} == {"likes": 3, "reposts": 1, "replies": 0, "quotes": 0}
    assert content["m.relates_to"] == {"rel_type": "m.reference", "event_id": "$post"}
    assert content["source"].startswith("https://")
    assert "reactions" not in content
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(sent) == 1
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(sent) == 2 and sent[1]["content"]["likes"] == 0


def test_import_after_a_recent_event_is_skipped_but_an_interaction_is_not(app):
    app.answers = [{"likes": 1}]
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(app.state.synapse.sent) == 1
    app.answers = [{"likes": 9}]
    run(post_counts._refresh(app, URI, interaction=False))  # after a restart, say
    assert app.fetched == [URI] and len(app.state.synapse.sent) == 1
    run(post_counts._refresh(app, URI, interaction=True))
    assert app.state.synapse.sent[-1]["content"]["likes"] == 9


def test_an_old_event_doesnt_stop_an_import(app):
    app.answers = [{"likes": 1}]
    run(post_counts._refresh(app, URI, interaction=True))
    app.state.synapse.sent[0]["content"]["fetched_at"] = int(time.time() * 1000) - 301_000
    app.answers = [{"likes": 2}]
    run(post_counts._refresh(app, URI, interaction=False))
    assert app.state.synapse.sent[-1]["content"]["likes"] == 2


def test_local_and_unmirrored_posts_are_left_alone(app):
    app.answers = [{"likes": 5}, {"likes": 5}]
    run(post_counts._refresh(app, LOCAL_URI, interaction=True))
    run(post_counts._refresh(app, "at://did:plc:other/app.bsky.feed.post/1", interaction=True))
    assert app.fetched == [] and app.state.synapse.sent == []


def test_cooldown_runs_one_refresh_at_its_end(app, monkeypatch):
    runs: list[tuple[str, bool]] = []

    delays: list[float] = []

    async def fake_run(app_, uri, *, interaction, delay=0):
        runs.append((uri, interaction))
        delays.append(delay)

    monkeypatch.setattr(post_counts, "_run", fake_run)
    app.state.config.bridge.post_counts_refresh_seconds = 0.2

    async def scenario():
        post_counts.refresh_counts(app, URI)
        post_counts.refresh_counts(app, URI)
        post_counts.refresh_counts(app, URI)
        await asyncio.sleep(0.05)
        assert runs == [(URI, True)]
        await asyncio.sleep(0.3)

    run(scenario())
    assert runs == [(URI, True), (URI, True)]
    # The first waits for Bluesky to count what was just sent; the one
    # after the cooldown already has.
    assert delays == [post_counts.SETTLE_SECONDS, 0]


def test_an_import_inside_the_cooldown_waits_for_nothing(app, monkeypatch):
    runs: list[tuple[str, bool]] = []

    async def fake_run(app_, uri, *, interaction, delay=0):
        runs.append((uri, interaction))

    monkeypatch.setattr(post_counts, "_run", fake_run)
    app.state.config.bridge.post_counts_refresh_seconds = 0.1

    async def scenario():
        post_counts.refresh_counts(app, URI, interaction=False)
        post_counts.refresh_counts(app, URI, interaction=False)
        await asyncio.sleep(0.2)

    run(scenario())
    assert runs == [(URI, False)]


def test_turned_off_nothing_is_fetched(app, monkeypatch):
    runs = []

    async def fake_run(app_, uri, *, interaction, delay=0):
        runs.append(uri)

    monkeypatch.setattr(post_counts, "_run", fake_run)
    app.state.config.bridge.post_counts = False

    async def scenario():
        post_counts.refresh_counts(app, URI)
        post_counts.refresh_counts(app, None)
        await asyncio.sleep(0.02)

    run(scenario())
    assert runs == []


def _reaction(event_id, sender, key, target="$post"):
    return {
        "event_id": event_id, "type": "m.reaction", "sender": sender,
        "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": target, "key": key}},
    }


def test_counts_are_net_of_what_matrix_already_shows(app):
    synapse, repository = app.state.synapse, app.state.repository
    synapse.reactions = [
        _reaction("$ghost", "@bsky_did:example.org", "👍"),  # mirrored from Bluesky
        _reaction("$mine", "@q:example.org", "👍🏽\ufe0f"),  # a local like the bridge sent out
        _reaction("$mine2", "@q:example.org", "👍"),  # the same person again: counted once
        _reaction("$app", "@r:example.org", "👍"),  # liked from a Bluesky app before reacting
        _reaction("$unsent", "@other:example.org", "👍"),  # never reached Bluesky
        _reaction("$repost", "@q:example.org", "🔁"),
        _reaction("$fire", "@bsky_did:example.org", "🔥"),  # Bluesky has no emoji reactions
        _reaction("$elsewhere", "@bsky_did:example.org", "👍", target="$other"),
    ]
    repository.records = {
        "@q:example.org": [("app.bsky.feed.like", URI), ("app.bsky.feed.repost", URI)],
        "@r:example.org": [("app.bsky.feed.like", URI)],
        "@other:example.org": [("app.bsky.feed.like", "at://did:plc:x/app.bsky.feed.post/elsewhere")],
    }
    app.answers = [{"likes": 6, "reposts": 1, "replies": 2, "quotes": 0}]
    run(post_counts._refresh(app, URI, interaction=True))
    content = synapse.sent[-1]["content"]
    assert (content["likes"], content["reposts"], content["replies"]) == (3, 0, 2)
    assert content["matrix_excluded"] == ["likes", "reposts"]


def test_netting_floors_at_zero_and_all_zero_is_not_stored(app):
    synapse = app.state.synapse
    synapse.reactions = [_reaction("$g1", "@bsky_a:example.org", "👍"), _reaction("$g2", "@bsky_b:example.org", "👍")]
    app.answers = [{"likes": 1, "reposts": 0}]
    run(post_counts._refresh(app, URI, interaction=True))
    assert synapse.sent == []
    app.answers = [{"likes": 1, "reposts": 0, "replies": 1}]
    run(post_counts._refresh(app, URI, interaction=True))
    assert synapse.sent[-1]["content"]["likes"] == 0


def test_an_event_from_before_netting_is_rewritten_once(app):
    synapse = app.state.synapse
    synapse.sent.append({
        "type": COUNTS_EVENT_TYPE, "sender": BOT, "room_id": "!room:example.org",
        "content": {"likes": 3, "m.relates_to": {"rel_type": "m.reference", "event_id": "$post"}},
    })
    app.answers = [{"likes": 3}, {"likes": 3}]
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(synapse.sent) == 2 and synapse.sent[-1]["content"]["matrix_excluded"] == ["likes", "reposts"]
    run(post_counts._refresh(app, URI, interaction=True))
    assert len(synapse.sent) == 2


def test_reposts_shown_as_repost_records_are_netted_once_per_person(app):
    synapse, repository = app.state.synapse, app.state.repository
    # q reposted from Matrix (a card in their Profile Room, no 🔁 on the post).
    repository.accounts = {"did:plc:q": "@q:example.org", "did:plc:other": "@other:example.org"}
    repository.matrix_reposts = [
        ("did:plc:q", URI),
        ("did:plc:other", "at://did:plc:x/app.bsky.feed.post/elsewhere"),  # another post
    ]
    # Two followed accounts' reposts mirrored as cards; one also left a 🔁.
    repository.cards = {"bafypost": [
        "at://did:plc:card1/app.bsky.feed.repost/1",
        "at://did:plc:card2/app.bsky.feed.repost/2",
    ]}
    synapse.reactions = [
        _reaction("$g", "@bsky_card2:example.org", "🔁"),  # the same person as their card
        _reaction("$m", "@matrixonly:example.org", "🔁"),  # never reached Bluesky
    ]
    app.answers = [{"likes": 0, "reposts": 5}]
    run(post_counts._refresh(app, URI, interaction=True))
    # q, card1 and card2 (once, though card and 🔁) come off; the
    # Matrix-only 🔁 and the other post's repost don't.
    assert synapse.sent[-1]["content"]["reposts"] == 2


def test_repost_records_arent_netted_when_cards_carry_no_relation(app):
    synapse, repository = app.state.synapse, app.state.repository
    app.state.config.bridge.set_msc4501_relates_to = False
    repository.accounts = {"did:plc:q": "@q:example.org"}
    repository.matrix_reposts = [("did:plc:q", URI)]
    repository.cards = {"bafypost": ["at://did:plc:card1/app.bsky.feed.repost/1"]}
    app.answers = [{"reposts": 3}]
    run(post_counts._refresh(app, URI, interaction=True))
    assert synapse.sent[-1]["content"]["reposts"] == 3


def _senders_fake(fake_cls, bot_level):
    fake = fake_cls()
    fake.state[("!room", "m.room.create")] = {"room_version": "11"}
    fake.state[("!room", "m.room.power_levels")] = {
        "users": {BOT: bot_level, "@admin:example.org": 100},
        "state_default": 50,
        "events": {"m.room.power_levels": 100},
    }
    fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)] = {"senders": ["@other_bridge:example.org"]}
    return fake


def test_senders_list_names_the_bot_and_locks_its_level():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeSynapse, 100)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    senders = fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"]
    assert senders == ["@other_bridge:example.org", BOT]
    levels = fake.state[("!room", "m.room.power_levels")]
    assert levels["events"][post_counts.SENDERS_EVENT_TYPE] == 100
    assert levels["users"]["@admin:example.org"] == 100
    # Checked once a while, not on every counts event.
    writes = len(fake.state_senders)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert len(fake.state_senders) == writes


def test_senders_list_without_power_to_lock_it():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeSynapse, 50)
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert BOT in fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"]
    assert post_counts.SENDERS_EVENT_TYPE not in fake.state[("!room", "m.room.power_levels")]["events"]


def test_senders_list_already_naming_the_bot_is_left_alone():
    post_counts._LISTED.clear()
    fake = _senders_fake(FakeSynapse, 100)
    fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)] = {"senders": [BOT]}
    fake.state[("!room", "m.room.power_levels")]["events"][post_counts.SENDERS_EVENT_TYPE] = 100
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state_senders == []


def test_senders_list_in_a_ghosts_own_v12_room():
    # The ghost created the room, so it outranks everyone without being
    # in the users list, and the bot has no power there.
    post_counts._LISTED.clear()
    fake = FakeSynapse()
    fake.creator = GHOST
    fake.state[("!room", "m.room.create")] = {"room_version": "12"}
    fake.state[("!room", "m.room.power_levels")] = {"users": {}, "state_default": 50, "events": {"m.room.power_levels": 100}}
    assert run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state[("!room", post_counts.SENDERS_EVENT_TYPE)]["senders"] == [BOT]
    assert fake.state[("!room", "m.room.power_levels")]["events"][post_counts.SENDERS_EVENT_TYPE] == 100
    assert {sender for _, sender in fake.state_senders} == {GHOST}


def test_senders_list_not_written_by_someone_elses_creator():
    post_counts._LISTED.clear()
    fake = FakeSynapse()
    fake.creator = "@someone:example.org"
    fake.state[("!room", "m.room.create")] = {"room_version": "12"}
    fake.state[("!room", "m.room.power_levels")] = {"users": {}, "state_default": 50}
    assert not run(post_counts.ensure_listed(fake, "!room", BOT, PREFIX))
    assert fake.state_senders == []
