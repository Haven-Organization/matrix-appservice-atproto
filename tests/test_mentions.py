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


def test_an_edit_only_notifies_who_it_newly_mentions() -> None:
    import asyncio

    from bridge.synapse_client import SynapseClient, newly_mentioned

    q, r = "@q:example.org", "@r:example.org"
    assert newly_mentioned({"user_ids": [q, r]}, {"user_ids": [q]}) == {"user_ids": [r]}
    assert newly_mentioned({"user_ids": [q]}, {"user_ids": [q]}) == {}
    assert newly_mentioned({"room": True}, {}) == {"room": True}
    assert newly_mentioned({"room": True}, {"room": True}) == {}

    original = {"type": "m.room.message", "content": {"body": "hi q", "m.mentions": {"user_ids": [q]}}}
    first_edit = {"type": "m.room.message", "content": {"m.new_content": {"body": "hi q r", "m.mentions": {"user_ids": [q, r]}}}}

    def send(events, mentions):
        client = SynapseClient("http://hs.invalid", as_token="AS")
        sent = []

        async def request(method, path, **kwargs):
            if method == "GET":
                event = events.get(path.rsplit("/", 1)[-1].replace("%24", "$"))
                if event is None:
                    from bridge.synapse_client import SynapseError
                    raise SynapseError(404, "M_NOT_FOUND", "gone")
                return event
            sent.append(kwargs["json_body"])
            return {"event_id": "$edit"}

        client._request = request
        edit = {"body": "* hi", "m.mentions": mentions, "m.new_content": {"body": "hi", "m.mentions": mentions},
                "m.relates_to": {"rel_type": "m.replace", "event_id": "$post"}}
        asyncio.run(client.send_message_event("!room:example.org", edit, as_user_id="@ghost:example.org"))
        return sent[0]

    # Against the original: q was already mentioned, r is new.
    out = send({"$post": original}, {"user_ids": [q, r]})
    assert out["m.mentions"] == {"user_ids": [r]}
    assert out["m.new_content"]["m.mentions"] == {"user_ids": [q, r]}
    # Against the newest edit the server bundles: nobody is new.
    bundled = {**original, "unsigned": {"m.relations": {"m.replace": first_edit}}}
    assert send({"$post": bundled}, {"user_ids": [q, r]})["m.mentions"] == {}
    # An older server bundles only the edit's ID.
    by_id = {**original, "unsigned": {"m.relations": {"m.replace": {"event_id": "$first"}}}}
    assert send({"$post": by_id, "$first": first_edit}, {"user_ids": [q, r]})["m.mentions"] == {}
    # The replaced version can't be read: nobody is notified again.
    assert send({}, {"user_ids": [q]})["m.mentions"] == {}
