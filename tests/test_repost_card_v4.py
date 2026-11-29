"""Repost cards for posts on other networks (``repost_card_record_v4``)."""

from __future__ import annotations

from bridge.matrix_records import repost_card_record_v3, repost_card_record_v4

LINK = "https://social.example.org/@purism/117697220252312238"
TEXT = "10 Reasons to back it\n1. Make your phone answer to you\n2. Feel more confident"


def _haven_record(**inline: object) -> dict:
    """A Haven repost record: the body is a matrix.to link, the text only in
    the relation's inline copy of the reposted post."""
    return {
        "event_id": "$card",
        "room_id": "!profile:example.org",
        "origin_server_ts": 1795935379447,
        "content": {
            "msgtype": "m.text",
            "body": "https://matrix.to/#/!r:example.org/$post",
            "org.matrix.msc4501.social.relates_to": {
                "rel_type": "org.matrix.msc4501.social.repost",
                "room_id": "!r:example.org",
                "event_id": "$post",
                "displayname": "Purism",
                "content": {"msgtype": "m.text", "body": TEXT, "external_url": LINK, **inline},
            },
        },
    }


def test_haven_record_carries_the_text_and_ends_with_rt() -> None:
    record = repost_card_record_v4(_haven_record(), link=LINK)
    assert record["text"] == f"🔁 reposted Purism's post:\n\n{TEXT}\n\nRT: {LINK}"
    [facet] = record["facets"]
    encoded = record["text"].encode("utf-8")
    assert encoded[facet["index"]["byteStart"]:facet["index"]["byteEnd"]].decode() == LINK
    assert facet["features"][0]["uri"] == LINK
    assert record["embed"]["external"] == {"uri": LINK, "title": "Purism", "description": ""}
    # v3 had no text for such a record: kept as it was for rebuilds.
    assert repost_card_record_v3(_haven_record(), link=LINK)["text"] == "🔁 reposted Purism's post:"


def test_media_is_embedded_instead_of_a_link_card() -> None:
    media = {"$type": "app.bsky.embed.images", "images": []}
    record = repost_card_record_v4(_haven_record(), media=media, link=LINK)
    assert record["embed"] is media and record["text"].endswith(f"RT: {LINK}")


def test_long_text_is_clipped_to_fit_with_the_rt_line() -> None:
    record = repost_card_record_v4(_haven_record(body="word " * 200), link=LINK)
    assert len(record["text"]) <= 300 and record["text"].endswith(f"…\n\nRT: {LINK}")


def test_uncaptioned_image_filename_is_left_out() -> None:
    record = repost_card_record_v4(_haven_record(msgtype="m.image", body="a.png", filename="a.png"), link=LINK)
    assert record["text"] == f"🔁 reposted Purism's post:\n\nRT: {LINK}"
