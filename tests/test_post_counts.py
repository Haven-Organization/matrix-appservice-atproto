"""External post counts (bridge.post_counts): what gets stored, when it
is skipped, the cooldown with its one delayed refresh, and the off switch.
Against a fake Synapse and a fake AppView fetch.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

import bridge.post_counts as post_counts
from bridge.post_counts import COUNTS_EVENT_TYPE

URI = "at://did:plc:remote/app.bsky.feed.post/3abc"
LOCAL_URI = "at://did:plc:local/app.bsky.feed.post/3def"
BOT = "@bluesky:example.org"


def run(coroutine):
    return asyncio.run(coroutine)


class FakeSynapse:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def latest_relation(self, room_id, event_id, rel_type, event_type, *, as_user_id):
        mine = [e for e in self.sent if e["content"]["m.relates_to"]["event_id"] == event_id]
        return mine[-1] if mine else None

    async def send_message_event(self, room_id, content, *, as_user_id, event_type="m.room.message", ts=None):
        assert event_type == COUNTS_EVENT_TYPE
        self.sent.append({"type": event_type, "sender": as_user_id, "room_id": room_id, "content": content})
        return f"$counts{len(self.sent)}"


class FakeRepository:
    async def get_account(self, did):
        return object() if did == "did:plc:local" else None

    async def get_mirrored_post(self, uri):
        if uri in (URI, LOCAL_URI):
            return SimpleNamespace(room_id="!room:example.org", event_ids=["$post", "$part2"])
        return None


@pytest.fixture
def app(monkeypatch):
    post_counts._last_refresh.clear()
    post_counts._waiting.clear()
    config = SimpleNamespace(
        bridge=SimpleNamespace(post_counts=True, post_counts_refresh_seconds=300),
        appservice=SimpleNamespace(bot_localpart="bluesky"),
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
