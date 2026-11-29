"""Who a message tags in m.mentions: nobody unless it says so
(bridge.synapse_client.with_mentions_default), and on a mirrored post the
local users its mention facets name (bridge.post_mirroring).

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

USER = "@carol:example.org"


def test_messages_carry_an_empty_mentions_by_default() -> None:
    from bridge.synapse_client import with_mentions_default

    assert with_mentions_default({"body": "hi q"}) == {"body": "hi q", "m.mentions": {}}
    tagged = {"body": "liked", "m.mentions": {"user_ids": ["@q:example.org"]}}
    assert with_mentions_default(tagged) == tagged
    edit = with_mentions_default({"body": "* x", "m.new_content": {"body": "x"}})
    assert edit["m.new_content"] == {"body": "x", "m.mentions": {}}


def test_mirrored_posts_tag_mentioned_local_users() -> None:
    from bridge.post_mirroring import mentioned_local_users

    class Repository:
        async def get_account(self, did):
            return SimpleNamespace(matrix_user_id=USER) if did == "did:plc:carol" else None

    app = SimpleNamespace(state=SimpleNamespace(repository=Repository()))
    mention = "app.bsky.richtext.facet#mention"
    facets = [
        {"index": {"byteStart": 0, "byteEnd": 6}, "features": [{"$type": mention, "did": "did:plc:carol"}]},
        {"index": {"byteStart": 7, "byteEnd": 11}, "features": [{"$type": mention, "did": "did:plc:dave"}]},
        {"index": {"byteStart": 12, "byteEnd": 18}, "features": [{"$type": "app.bsky.richtext.facet#link", "uri": "https://x"}]},
        {"index": {"byteStart": 19, "byteEnd": 25}, "features": [{"$type": mention, "did": "did:plc:carol"}]},
    ]
    assert asyncio.run(mentioned_local_users(app, facets)) == [USER]
    assert asyncio.run(mentioned_local_users(app, None)) == []
