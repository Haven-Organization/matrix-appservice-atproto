"""Repost, quote and cross-posted reply records an MSC4501 client posts in
a Profile Room (bridge.msc4501_records), driven through the appservice's
event dispatch with a real Pds: what each publishes, the 🔁 reaction and
thread reply such clients send alongside, and edits.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import io
import json

import pytest
from PIL import Image

from bridge import appservice_routes, interactions, repost_cards
from bridge.atproto.cid import CID
from bridge.matrix_records import (
    post_record_v4,
    post_record_v5,
    post_record_v6,
    repost_card_record_v4,
    repost_card_record_v5,
    repost_card_record_v6,
    repost_card_record_v7,
)
from bridge.msc4501_records import NONE, classify
from bridge.post_mirroring import REPOST_COLLECTION
from bridge.repository import MirroredPost
from bridge.synapse_client import MediaDownload
from tests import test_identities, test_posters
from tests.test_identities import ALICE, run

env = test_identities.env
posters_env = test_posters.posters_env

POST = "app.bsky.feed.post"
REL = "org.matrix.msc4501.social.relates_to"
REPOST = "org.matrix.msc4501.social.repost"
REPLY = "org.matrix.msc4501.social.reply"
SB = "org.matrix.msc4501.social.body"
SFB = "org.matrix.msc4501.social.formatted_body"

BOB_ROOM = "!bob:example.org"
BOB = "@bsky_bob:example.org"
BOB_DID = "did:plc:bobbobbobbobbobbobbobbob"
AP_ROOM = "!ap:example.org"
AP_LINK = "https://social.example.org/@carol/1"
ORIGINAL_TEXT = "The original post\nwith two lines"


def _png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 3), (200, 10, 10)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def rec(posters_env):
    env = posters_env
    synapse = env.synapse
    synapse.downloads = []
    png = _png()

    async def download_media(mxc):
        synapse.downloads.append(mxc)
        return MediaDownload(content=png, content_type="image/png")

    synapse.download_media = download_media
    env.app.state.background_tasks = set()
    config = env.app.state.config
    env.app.state.config = dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, repost_reaction_grace_seconds=0.05)
    )
    request = type("Request", (), {"app": env.app})()
    counter = iter(range(1, 1000))

    # Bob's Bluesky posts, mirrored into his room.
    def bluesky_post(rkey: str) -> dict:
        event_id = f"$bob_{rkey}"
        uri = f"at://{BOB_DID}/{POST}/{rkey}"
        cid = str(CID.for_raw(rkey.encode()))
        run(env.repository.add_mirrored_post(MirroredPost(uri=uri, room_id=BOB_ROOM, event_ids=[event_id], cid=cid)))
        synapse.events[event_id] = {
            "type": "m.room.message", "sender": BOB, "room_id": BOB_ROOM, "event_id": event_id,
            "origin_server_ts": 1764806000000,
            "content": {"msgtype": "m.text", "body": ORIGINAL_TEXT, "external_url": f"https://bsky.app/profile/bob/post/{rkey}"},
        }
        return {"event_id": event_id, "uri": uri, "cid": cid}

    # A fediverse post another bridge mirrored.
    synapse.events["$ap1"] = {
        "type": "m.room.message", "sender": "@ap_carol:example.org", "room_id": AP_ROOM, "event_id": "$ap1",
        "origin_server_ts": 1764806000000,
        "content": {"msgtype": "m.text", "body": ORIGINAL_TEXT, "external_url": AP_LINK},
    }

    # What was written, to read the records' content back.
    written: list = []
    pds = env.app.state.pds
    apply_writes, put_record = pds.apply_writes, pds.put_record

    async def recording_apply_writes(did, writes):
        written.extend(writes)
        return await apply_writes(did, writes)

    async def recording_put_record(did, collection, rkey, record, **kwargs):
        written.append(type("Put", (), {"action": "put", "collection": collection, "rkey": rkey, "record": record})())
        return await put_record(did, collection, rkey, record, **kwargs)

    pds.apply_writes, pds.put_record = recording_apply_writes, recording_put_record

    async def asend(event_type, sender, room, content, ts=1764806400000, **extra):
        event_id = f"$r{next(counter)}"
        event = {
            "type": event_type, "sender": sender, "room_id": room, "event_id": event_id,
            "origin_server_ts": ts, "content": content, **extra,
        }
        synapse.events[event_id] = event
        await appservice_routes._handle_event(request, event)
        return event_id

    async def settle():
        await asyncio.gather(*list(env.app.state.background_tasks))

    def send(*args, **kwargs):
        async def go():
            event_id = await asend(*args, **kwargs)
            await settle()
            return event_id

        return run(go())

    def created(collection=POST):
        return [w.record for w in written if w.action in ("create", "put") and w.collection == collection]

    def all_rows(collection):
        return [row for row in run(env.repository.list_records(env.alice.did)) if row.collection == collection]

    env.__dict__.update(
        bluesky_post=bluesky_post, asend=asend, settle=settle, send=send, written=written, created=created,
        all_rows=all_rows, request=request,
    )
    return env


def relation(rel_type, target_room, target_event, **extra):
    return {"rel_type": rel_type, "room_id": target_room, "event_id": target_event, "sender": BOB,
            "displayname": "Bob", "via": ["example.org"], **extra}


def quote_content(target_room, target_event, caption, **extra):
    """A quote record: the body written for other clients, the caption in
    social.body, the original inline."""
    body = (f"{caption}\n\n🔁 reposted Bob's post:\n> The original post\n> with two lines\n"
            f"https://matrix.to/#/{target_room}/{target_event}")
    return {
        "msgtype": "m.text", "body": body, SB: caption, SFB: caption,
        REL: relation(REPOST, target_room, target_event,
                      content={"msgtype": "m.text", "body": ORIGINAL_TEXT}),
        **extra,
    }


def reply_content(target_room, target_event, text):
    return {
        "msgtype": "m.text",
        "body": f"⤵️ Reply to Bob's post:\n\n{text}\n\nhttps://matrix.to/#/{target_room}/{target_event}",
        SB: text, SFB: text,
        REL: relation(REPLY, target_room, target_event, content={"msgtype": "m.text", "body": ORIGINAL_TEXT}),
    }


def thread_reply(target_event, text):
    return {"msgtype": "m.text", "body": text,
            "m.relates_to": {"rel_type": "m.thread", "event_id": target_event,
                             "is_falling_back": True, "m.in_reply_to": {"event_id": target_event}}}


# -- classification --------------------------------------------------------------------------


def test_classify_shapes():
    rel = relation(REPOST, "!r:example.org", "$post")
    inline = {**rel, "content_inline": True}
    assert classify({"body": "x", SB: "words", REL: inline}).kind == "plain"
    assert classify({"body": "x", SB: "", SFB: "", REL: rel}).kind == "plain"
    assert classify({"body": "https://matrix.to/#/!r:example.org/$post?via=example.org", REL: rel}).kind == "plain"
    assert classify({"body": "matrix:roomid/r:example.org/e/post", REL: rel}).kind == "plain"
    assert classify({"body": "https://matrix.to/#/%21r%3Aexample.org/%24post", REL: rel}).kind == "plain"
    # social.body empty but no formatted twin: not the plain shape.
    quote = classify({"msgtype": "m.text", "body": "long body", SB: "my take", SFB: "<b>my take</b>", REL: rel})
    assert (quote.kind, quote.text, quote.html, quote.own_media) == ("quote", "my take", "<b>my take</b>", False)
    media_only = classify({"msgtype": "m.image", "body": "pic.png", "url": "mxc://example.org/p", REL: rel})
    assert (media_only.kind, media_only.text, media_only.own_media) == ("quote", "", True)
    # What the bridges send for one now: the fallback header in body, and an
    # empty social.body saying there's no caption.
    wordless = classify({"msgtype": "m.image", "body": "🔁 reposted X's post:", "url": "mxc://example.org/p", SB: "", REL: rel})
    assert (wordless.kind, wordless.text, wordless.own_media) == ("quote", "", True)
    old = classify({"msgtype": "m.text", "body": "old take\n\nhttps://matrix.to/#/!r:example.org/$post", REL: rel})
    assert (old.kind, old.text) == ("quote", "old take")
    reply = classify(reply_content("!r:example.org", "$post", "hi there"))
    assert (reply.kind, reply.text) == ("reply", "hi there")
    old_reply = classify({"msgtype": "m.text", "body": "plain reply", REL: relation(REPLY, "!r:example.org", "$post")})
    assert (old_reply.kind, old_reply.text) == ("reply", "plain reply")
    assert classify({"msgtype": "m.text", "body": "a post"}) is NONE


# -- plain reposts ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", ["inline_text", "inline_image", "empty_social", "permalink"])
def test_plain_repost_of_a_bluesky_post_is_a_native_repost(rec, shape):
    target = rec.bluesky_post("plain")
    rel = relation(REPOST, BOB_ROOM, target["event_id"])
    content = {
        "inline_text": {"msgtype": "m.text", "body": ORIGINAL_TEXT, SB: ORIGINAL_TEXT, REL: {**rel, "content_inline": True}},
        "inline_image": {"msgtype": "m.image", "body": "a.png", "url": "mxc://example.org/copy",
                         SB: ORIGINAL_TEXT, REL: {**rel, "content_inline": True}},
        "empty_social": {"msgtype": "m.text", "body": "🔁 reposted Bob's post", SB: "", SFB: "",
                         REL: {**rel, "content": {"msgtype": "m.text", "body": ORIGINAL_TEXT}}},
        "permalink": {"msgtype": "m.text", "body": f"https://matrix.to/#/{BOB_ROOM}/{target['event_id']}", REL: rel},
    }[shape]
    record = rec.send("m.room.message", ALICE, rec.profile, content)
    [row] = rec.records(record)
    assert row.collection == REPOST_COLLECTION
    assert json.loads(row.source)["record"]["subject"]["uri"] == target["uri"]
    assert rec.created(POST) == []
    assert rec.synapse.downloads == []  # the inline copy of the image isn't uploaded again


def test_plain_repost_of_another_network_is_the_card_as_before(rec):
    content = {"msgtype": "m.text", "body": f"https://matrix.to/#/{AP_ROOM}/$ap1",
               REL: relation(REPOST, AP_ROOM, "$ap1", content={"msgtype": "m.text", "body": ORIGINAL_TEXT,
                                                               "external_url": AP_LINK})}
    rec.send("m.room.message", ALICE, rec.profile, content)
    [record] = rec.created()
    assert record["text"] == f"🔁 reposted Bob's post:\n\n{ORIGINAL_TEXT}\n\nRT: {AP_LINK}"
    event = {"event_id": "$x", "room_id": rec.profile, "origin_server_ts": 1764806400000, "content": content}
    assert repost_card_record_v5(event, link=AP_LINK) == repost_card_record_v4(event, link=AP_LINK)


# -- quotes ----------------------------------------------------------------------------------


def test_quote_of_a_bluesky_post_is_a_quote_post_with_caption_and_own_media(rec):
    target = rec.bluesky_post("q1")
    content = quote_content(BOB_ROOM, target["event_id"], "my take on it")
    content.update(msgtype="m.image", url="mxc://example.org/mine", filename="mine.png")
    quote = rec.send("m.room.message", ALICE, rec.profile, content)
    [row] = rec.records(quote)
    assert row.collection == POST
    [record] = rec.created()
    assert record["text"] == "my take on it"
    assert record["embed"]["$type"] == "app.bsky.embed.recordWithMedia"
    assert record["embed"]["record"]["record"]["uri"] == target["uri"]
    assert record["embed"]["media"]["$type"] == "app.bsky.embed.images"
    assert rec.synapse.downloads == ["mxc://example.org/mine"]
    assert rec.all_rows(REPOST_COLLECTION) == []
    assert json.loads(row.source)["v"] == 6


def test_media_only_quote_of_a_bluesky_post(rec):
    target = rec.bluesky_post("q2")
    content = {"msgtype": "m.image", "body": "pic.png", "url": "mxc://example.org/pic",
               REL: relation(REPOST, BOB_ROOM, target["event_id"], content={"msgtype": "m.text", "body": ORIGINAL_TEXT})}
    rec.send("m.room.message", ALICE, rec.profile, content)
    [record] = rec.created()
    assert record["text"] == ""
    assert record["embed"]["record"]["record"]["uri"] == target["uri"]
    assert record["embed"]["media"]["$type"] == "app.bsky.embed.images"


def test_quote_of_another_network_leads_the_card_with_the_caption(rec):
    content = quote_content(AP_ROOM, "$ap1", "worth reading https://example.org/more")
    quote = rec.send("m.room.message", ALICE, rec.profile, content)
    [record] = rec.created()
    assert record["text"] == (
        f"worth reading https://example.org/more\n\n🔁 reposted Bob's post:\n\n{ORIGINAL_TEXT}\n\nRT: {AP_LINK}"
    )
    uris = [facet["features"][0]["uri"] for facet in record["facets"]]
    assert uris == ["https://example.org/more", AP_LINK]
    for facet in record["facets"]:
        index = facet["index"]
        assert record["text"].encode()[index["byteStart"]:index["byteEnd"]].decode() == facet["features"][0]["uri"]
    assert json.loads(rec.records(quote)[0].source)["v"] == 7


def test_chat_is_never_posted(rec):
    chat = "software.haven.social.chat"
    rec.send("m.room.message", ALICE, rec.profile, {"msgtype": "m.text", "body": "just chatting", chat: True})
    rec.send("m.room.message", ALICE, rec.profile, {"msgtype": "m.text", "body": "] an aside"})
    # A reply in chat to a Bluesky post isn't answered on Bluesky either.
    original = rec.bluesky_post("3chat")
    rec.send("m.room.message", ALICE, BOB_ROOM, {
        "msgtype": "m.text", "body": "a reply in chat", chat: True,
        "m.relates_to": {"m.in_reply_to": {"event_id": original["event_id"]}},
    })
    assert rec.created() == []
    rec.send("m.room.message", ALICE, rec.profile, {"msgtype": "m.text", "body": "a post", chat: False})
    assert [r["text"] for r in rec.created()] == ["a post"]


def test_quote_of_a_plain_matrix_post(rec):
    content = quote_content("!chat:example.org", "$unreadable", "a Matrix post")
    rec.send("m.room.message", ALICE, rec.profile, content)
    [record] = rec.created()
    assert record["text"] == f"a Matrix post\n\n🔁 reposted Bob's post:\n\n{ORIGINAL_TEXT}"
    assert "embed" not in record


def test_long_caption_and_original_fit_one_post():
    content = quote_content(AP_ROOM, "$ap1", "word " * 80, external_url=AP_LINK)
    content[REL]["content"]["body"] = "other " * 80
    record = repost_card_record_v5({"content": content, "origin_server_ts": 0})
    assert len(record["text"]) <= 300 and record["text"].endswith(f"RT: {AP_LINK}")
    assert record["text"].startswith("word word")


def test_v6_leaves_out_the_quoted_posts_own_link_to_what_it_quotes():
    # A Nostr post that quotes another, as older Nostr bridge copies have it:
    # its social.body ends with a "post" line linking to the post it quotes.
    inner = "$inner"
    nostr_post = {
        "msgtype": "m.text",
        "body": "my opinion\n\npost\n\n🔁 reposted Ann's post:\n> older",
        "org.matrix.msc4501.social.body": "my opinion\n\npost",
        "org.matrix.msc4501.social.formatted_body": (
            f'my opinion<br><br><a href="https://matrix.to/#/!n:example.org/{inner}">post</a>'
        ),
        "org.matrix.msc4501.social.relates_to": {
            "rel_type": "org.matrix.msc4501.social.repost", "room_id": "!n:example.org", "event_id": inner,
        },
    }
    content = quote_content("!n:example.org", "$quoted", "my words", external_url=AP_LINK)
    content[REL]["content"] = nostr_post
    event = {"content": content, "origin_server_ts": 0}
    assert "my opinion\n\npost" in repost_card_record_v5(event)["text"]
    text = repost_card_record_v6(event)["text"]
    assert text == f"my words\n\n🔁 reposted Bob's post:\n\nmy opinion\n\nRT: {AP_LINK}"
    # A link to some other post stays.
    nostr_post["org.matrix.msc4501.social.relates_to"]["event_id"] = "$elsewhere"
    assert "my opinion\n\npost" in repost_card_record_v6(event)["text"]
    # As a plain repost card's own text too.
    plain = {"body": "🔁 reposted Bob's post:", SB: "", REL: {"rel_type": "org.matrix.msc4501.social.repost", "event_id": "$q",
                                "displayname": "Bob", "content": dict(nostr_post)}}
    plain[REL]["content"]["org.matrix.msc4501.social.relates_to"] = {"event_id": inner}
    record = repost_card_record_v6({"content": plain, "origin_server_ts": 0}, link=AP_LINK)
    assert record["text"] == f"🔁 reposted Bob's post:\n\nmy opinion\n\nRT: {AP_LINK}"



def test_a_repost_of_a_boost_never_says_only_its_matrix_link():
    """A Haven repost of a fediverse boost card: the card's body (and so
    the record's ``social.body``) is only its matrix.to link to the
    boosted post, which is no text of anyone's."""
    permalink = "https://matrix.to/#/!v:example.org/$boosted?via=example.org"
    content = {
        "msgtype": "m.video", "body": "https://matrix.to/#/!g:example.org/$boost", "filename": "a.mp4",
        "external_url": AP_LINK, SB: permalink,
        REL: {"rel_type": "org.matrix.msc4501.social.repost", "room_id": "!g:example.org", "event_id": "$boost",
              "displayname": "Gary", "content_inline": True},
    }
    event = {"content": content, "origin_server_ts": 0}
    assert "matrix.to" in repost_card_record_v6(event, link=AP_LINK)["text"]
    assert repost_card_record_v7(event, link=AP_LINK)["text"] == f"🔁 reposted Gary's post:\n\nRT: {AP_LINK}"
    # Words around a permalink are words.
    content[SB] = f"look {permalink}"
    assert "look" in repost_card_record_v7(event, link=AP_LINK)["text"]

# -- cross-posted replies --------------------------------------------------------------------


def test_cross_posted_reply_to_another_network_says_only_the_reply(rec):
    rec.send("m.room.message", ALICE, rec.profile, reply_content(AP_ROOM, "$ap1", "I agree"))
    [record] = rec.created()
    assert record["text"] == "⤵️ Reply to Bob's post:\n\nI agree"
    assert "matrix.to" not in record["text"]


def test_cross_posted_reply_to_a_bluesky_post_is_a_native_reply(rec):
    target = rec.bluesky_post("r1")
    rec.send("m.room.message", ALICE, rec.profile, reply_content(BOB_ROOM, target["event_id"], "I agree"))
    [record] = rec.created()
    assert record["text"] == "I agree"
    assert record["reply"]["parent"]["uri"] == target["uri"]


@pytest.mark.parametrize("thread_first", [True, False])
def test_thread_reply_and_its_cross_posted_copy_publish_once(rec, thread_first):
    target = rec.bluesky_post("r2")

    async def scenario():
        thread = (BOB_ROOM, thread_reply(target["event_id"], "same reply"))
        feed = (rec.profile, reply_content(BOB_ROOM, target["event_id"], "same reply"))
        for room, content in (thread, feed) if thread_first else (feed, thread):
            await rec.asend("m.room.message", ALICE, room, content)

    run(scenario())
    replies = [r for r in rec.created() if (r.get("reply") or {}).get("parent", {}).get("uri") == target["uri"]]
    assert [r["text"] for r in replies] == ["same reply"]
    # A later reply of its own, in the thread, is a reply of its own.
    rec.send("m.room.message", ALICE, BOB_ROOM, thread_reply(target["event_id"], "another thought"), ts=1764809999000)
    replies = [r for r in rec.created() if (r.get("reply") or {}).get("parent", {}).get("uri") == target["uri"]]
    assert [r["text"] for r in replies] == ["same reply", "another thought"]


# -- the 🔁 reaction sent alongside ------------------------------------------------------------


@pytest.mark.parametrize("reaction_first", [True, False])
def test_reaction_and_quote_publish_only_the_quote(rec, reaction_first):
    target = rec.bluesky_post("q3")

    async def scenario():
        react = ("m.reaction", ALICE, BOB_ROOM,
                 {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}})
        quote = ("m.room.message", ALICE, rec.profile, quote_content(BOB_ROOM, target["event_id"], "hot take"))
        for args in (react, quote) if reaction_first else (quote, react):
            await rec.asend(*args)
        await rec.settle()

    run(scenario())
    assert rec.all_rows(REPOST_COLLECTION) == []
    assert [r["text"] for r in rec.created()] == ["hot take"]


@pytest.mark.parametrize("reaction_first", [True, False])
def test_reaction_and_plain_record_repost_once(rec, reaction_first):
    target = rec.bluesky_post("p2")
    rel = {**relation(REPOST, BOB_ROOM, target["event_id"]), "content_inline": True}

    async def scenario():
        react = ("m.reaction", ALICE, BOB_ROOM,
                 {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}})
        record = ("m.room.message", ALICE, rec.profile, {"msgtype": "m.text", "body": ORIGINAL_TEXT, SB: ORIGINAL_TEXT, REL: rel})
        for args in (react, record) if reaction_first else (record, react):
            await rec.asend(*args)
        await rec.settle()

    run(scenario())
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1


def test_a_reaction_alone_reposts_after_the_grace_and_not_if_taken_back(rec):
    target = rec.bluesky_post("p3")
    reaction = {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}}
    rec.send("m.reaction", ALICE, BOB_ROOM, reaction)
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1

    other = rec.bluesky_post("p4")

    async def scenario():
        event_id = await rec.asend("m.reaction", ALICE, BOB_ROOM, {"m.relates_to": {**reaction["m.relates_to"], "event_id": other["event_id"]}})
        rec.synapse.events[event_id] = {**rec.synapse.events[event_id], "content": {}}  # redacted meanwhile
        await rec.settle()

    run(scenario())
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1


def test_no_grace_reposts_at_once(rec):
    config = rec.app.state.config
    rec.app.state.config = dataclasses.replace(
        config, bridge=dataclasses.replace(config.bridge, repost_reaction_grace_seconds=0.0)
    )
    target = rec.bluesky_post("p5")
    run(rec.asend("m.reaction", ALICE, BOB_ROOM,
                  {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}}))
    assert not rec.app.state.background_tasks
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1


# -- edits -----------------------------------------------------------------------------------


def edit_of(target, new_content):
    return {"msgtype": "m.text", "body": f"* {new_content['body']}", "m.new_content": new_content,
            "m.relates_to": {"rel_type": "m.replace", "event_id": target}}


def test_editing_a_quote_of_a_bluesky_post_keeps_the_quote(rec):
    target = rec.bluesky_post("e1")
    quote = rec.send("m.room.message", ALICE, rec.profile, quote_content(BOB_ROOM, target["event_id"], "first take"))
    rec.send("m.room.message", ALICE, rec.profile, edit_of(quote, quote_content(BOB_ROOM, target["event_id"], "second take")))
    first, second = rec.created()
    assert (first["text"], second["text"]) == ("first take", "second take")
    assert second["embed"] == {"$type": "app.bsky.embed.record", "record": {"uri": target["uri"], "cid": target["cid"]}}
    assert [row.collection for row in rec.records(quote)] == [POST]


def test_editing_a_quote_that_became_a_repost_makes_it_a_quote(rec):
    # Before quotes were told apart, a quote record of a Bluesky post
    # became a plain repost.
    target = rec.bluesky_post("e2")
    content = quote_content(BOB_ROOM, target["event_id"], "old take")
    quote = run(rec.asend("m.reaction", "@nobody:example.org", "!nowhere:example.org", {}))  # an event ID
    rec.synapse.events[quote] = {"type": "m.room.message", "sender": ALICE, "room_id": rec.profile,
                                 "event_id": quote, "origin_server_ts": 1764806400000, "content": content}
    account = rec.alice
    run(repost_cards._repost(rec.request, account, {"uri": target["uri"], "cid": target["cid"]}, quote))
    assert [row.collection for row in rec.records(quote)] == [REPOST_COLLECTION]
    rec.send("m.room.message", ALICE, rec.profile, edit_of(quote, quote_content(BOB_ROOM, target["event_id"], "new take")))
    [record] = rec.created(POST)
    assert record["text"] == "new take" and record["embed"]["record"]["uri"] == target["uri"]
    assert [row.collection for row in rec.records(quote)] == [POST]


def test_editing_a_cross_posted_reply_keeps_what_it_answers(rec):
    target = rec.bluesky_post("e3")
    reply = rec.send("m.room.message", ALICE, rec.profile, reply_content(BOB_ROOM, target["event_id"], "first"))
    rec.send("m.room.message", ALICE, rec.profile, edit_of(reply, reply_content(BOB_ROOM, target["event_id"], "second")))
    first, second = rec.created()
    assert second["text"] == "second" and second["reply"] == first["reply"]
    # And to another network: the header kept, the body never read.
    other = rec.send("m.room.message", ALICE, rec.profile, reply_content(AP_ROOM, "$ap1", "first"))
    rec.send("m.room.message", ALICE, rec.profile, edit_of(other, reply_content(AP_ROOM, "$ap1", "second")))
    assert rec.created()[-1]["text"] == "⤵️ Reply to Bob's post:\n\nsecond"


def test_editing_a_quote_of_another_network_updates_its_card(rec):
    quote = rec.send("m.room.message", ALICE, rec.profile, quote_content(AP_ROOM, "$ap1", "first take"))
    rec.send("m.room.message", ALICE, rec.profile, edit_of(quote, quote_content(AP_ROOM, "$ap1", "second take")))
    first, second = rec.created()
    assert first["text"].startswith("first take\n\n🔁 reposted Bob's post:")
    assert second["text"] == f"second take\n\n🔁 reposted Bob's post:\n\n{ORIGINAL_TEXT}\n\nRT: {AP_LINK}"
    [row] = rec.records(quote)
    source = json.loads(row.source)
    assert (source["kind"], source["v"]) == ("matrix_repost_card", 7)


def test_a_plain_repost_is_not_edited(rec):
    target = rec.bluesky_post("e4")
    rel = {**relation(REPOST, BOB_ROOM, target["event_id"]), "content_inline": True}
    plain = {"msgtype": "m.text", "body": ORIGINAL_TEXT, SB: ORIGINAL_TEXT, REL: rel}
    record = rec.send("m.room.message", ALICE, rec.profile, plain)
    rec.send("m.room.message", ALICE, rec.profile, edit_of(record, plain))
    assert [row.collection for row in rec.records(record)] == [REPOST_COLLECTION]
    assert rec.created(POST) == []


# -- old versions stay as they were ----------------------------------------------------------

_EVENTS = [
    {"msgtype": "m.text", "body": "hello [there](https://example.org/x) and https://example.org/y"},
    {"msgtype": "m.text", "body": "> quoted\n\nreal", "m.relates_to": {"m.in_reply_to": {"event_id": "$p"}}},
    {"msgtype": "m.image", "body": "caption", "filename": "a.png", "url": "mxc://example.org/a"},
    {"msgtype": "m.image", "body": "a.png", "url": "mxc://example.org/a"},
    {"msgtype": "m.text", "body": "word " * 100},
]


@pytest.mark.parametrize("content", _EVENTS)
def test_v6_is_v4_for_ordinary_messages(content):
    event = {"event_id": "$e", "room_id": "!r:example.org", "origin_server_ts": 1764806400000, "content": content}
    for part in range(3):
        assert post_record_v6(event, part=part) == post_record_v4(event, part=part)


def test_v5_still_reads_the_body_of_a_cross_posted_reply():
    event = {"event_id": "$e", "room_id": "!r:example.org", "origin_server_ts": 0,
             "content": reply_content(AP_ROOM, "$ap1", "I agree")}
    old = post_record_v5(event, reply_to={})
    assert old["text"].startswith("⤵️ Reply to Bob's post:\n\n⤵️ Reply to Bob's post:")
    assert post_record_v6(event, reply_to={})["text"] == "⤵️ Reply to Bob's post:\n\nI agree"


def test_v4_card_of_a_quote_is_unchanged():
    event = {"event_id": "$e", "room_id": "!r:example.org", "origin_server_ts": 0,
             "content": quote_content(AP_ROOM, "$ap1", "my take", external_url=AP_LINK)}
    assert repost_card_record_v4(event)["text"] == f"🔁 reposted Bob's post:\n\nmy take\n\nRT: {AP_LINK}"


def test_reaction_module_keeps_has_record_of():
    # bridge.repost_cards and the commands still dedup plain reposts by it.
    assert interactions.has_record_of is repost_cards.has_record_of


# A 🔁 that arrives after a sibling bridge's card.


NOSTR_BOT = "@nostr:example.org"


def _with_sibling(rec):
    config = rec.app.state.config
    rec.app.state.config = dataclasses.replace(
        config, appservice=dataclasses.replace(config.appservice, other_bot_users=(NOSTR_BOT,))
    )


def _card_key(rec, event_id):
    from bridge.profile_posts import EVENT_CARD_KEY

    return run(rec.repository.get_value(f"{EVENT_CARD_KEY}:{event_id}"))


def test_a_late_reaction_after_a_siblings_card_still_gets_this_bridges_card(rec):
    """Synapse may deliver a sibling's card for the owner's 🔁 before the
    🔁 itself. The card makes the native repost; the 🔁 then still gets
    this bridge's own card, and undoing it undoes the repost."""
    _with_sibling(rec)
    target = rec.bluesky_post("s1")
    rel = {**relation(REPOST, BOB_ROOM, target["event_id"]), "content_inline": True}
    card = rec.send("m.room.message", NOSTR_BOT, rec.profile, {
        "msgtype": "m.text", "body": f"https://matrix.to/#/{BOB_ROOM}/{target['event_id']}", SB: ORIGINAL_TEXT,
        REL: rel, "com.beeper.per_message_profile": {"id": ALICE, "displayname": "Alice"},
    })
    [row] = rec.all_rows(REPOST_COLLECTION)
    assert row.matrix_event_id == card and not _card_key(rec, card)
    reaction = rec.send("m.reaction", ALICE, BOB_ROOM,
                        {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}})
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1
    assert _card_key(rec, reaction)
    redacted = []

    async def redact_event(room_id, event_id, *, as_user_id, reason=None):
        redacted.append(event_id)

    rec.synapse.redact_event = redact_event
    rec.send("m.room.redaction", ALICE, BOB_ROOM, {"redacts": reaction}, redacts=reaction)
    assert redacted == [_card_key(rec, reaction).partition("|")[2]]
    assert rec.all_rows(REPOST_COLLECTION) == []


def test_a_reaction_after_the_owners_own_record_gets_no_card(rec):
    """The owner's MSC4501 repost record is the card: the 🔁 sent with it
    adds none."""
    _with_sibling(rec)
    target = rec.bluesky_post("s2")
    rel = {**relation(REPOST, BOB_ROOM, target["event_id"]), "content_inline": True}
    rec.send("m.room.message", ALICE, rec.profile, {"msgtype": "m.text", "body": ORIGINAL_TEXT, SB: ORIGINAL_TEXT, REL: rel})
    reaction = rec.send("m.reaction", ALICE, BOB_ROOM,
                        {"m.relates_to": {"rel_type": "m.annotation", "event_id": target["event_id"], "key": "🔁"}})
    assert len(rec.all_rows(REPOST_COLLECTION)) == 1
    assert not _card_key(rec, reaction)
