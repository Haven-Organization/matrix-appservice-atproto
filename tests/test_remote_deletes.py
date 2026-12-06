"""A post, repost or like deleted on Bluesky is redacted in Matrix by the
ghost of the account that deleted it, falling back to the bot when the
ghost can't.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import bridge.post_mirroring as post_mirroring
import bridge.reaction_mirroring as reaction_mirroring
from bridge.repository import MirroredPost
from bridge.synapse_client import SynapseError

DID = "did:plc:abc123"
GHOST = "@bsky_abc123:example.org"
BOT = "@bluesky:example.org"
POST = f"at://{DID}/app.bsky.feed.post/rkey1"


class FakeSynapse:
    def __init__(self, refuse: set[str] = frozenset()) -> None:
        self.refuse = refuse
        self.redactions: list[tuple[str, str, str, str | None]] = []

    async def redact_event(self, room_id, event_id, *, as_user_id, reason=None):
        if as_user_id in self.refuse:
            raise SynapseError(403, "M_FORBIDDEN", "forbidden")
        self.redactions.append((room_id, event_id, as_user_id, reason))


class FakeRepository:
    def __init__(self) -> None:
        self.mirrored = {POST: MirroredPost(POST, "!room:example.org", ["$a", "$b"], "cid")}
        self.values = {"mirrored_reaction:" + POST: "!other:example.org|$r"}

    async def get_mirrored_post(self, key):
        return self.mirrored.get(key)

    async def delete_mirrored_post(self, key):
        self.mirrored.pop(key, None)

    async def get_value(self, key):
        return self.values.get(key)

    async def delete_value(self, key):
        self.values.pop(key, None)


def _app(synapse: FakeSynapse) -> SimpleNamespace:
    config = SimpleNamespace(
        appservice=SimpleNamespace(bot_localpart="bluesky", user_prefix="bsky_"),
        synapse=SimpleNamespace(server_name="example.org"),
    )
    return SimpleNamespace(state=SimpleNamespace(config=config, synapse=synapse, repository=FakeRepository()))


def test_deleted_post_is_redacted_by_its_authors_ghost() -> None:
    app = _app(FakeSynapse())
    asyncio.run(post_mirroring.unmirror(app, POST))
    assert app.state.synapse.redactions == [
        ("!room:example.org", "$a", GHOST, "Deleted on Bluesky"),
        ("!room:example.org", "$b", GHOST, "Deleted on Bluesky"),
    ]
    assert app.state.repository.mirrored == {}


def test_bot_redacts_when_the_ghost_cannot() -> None:
    app = _app(FakeSynapse(refuse={GHOST}))
    asyncio.run(post_mirroring.unmirror(app, POST))
    assert [r[2] for r in app.state.synapse.redactions] == [BOT, BOT]


def test_undone_reaction_is_redacted_by_its_ghost(monkeypatch) -> None:
    monkeypatch.setattr(reaction_mirroring, "_key", lambda uri: "mirrored_reaction:" + uri)
    app = _app(FakeSynapse())
    asyncio.run(reaction_mirroring.unmirror_reaction(app, POST))
    assert app.state.synapse.redactions == [("!other:example.org", "$r", GHOST, "Deleted on Bluesky")]
