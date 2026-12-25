"""Keeping an account's repository in step with its Profile Room.

- A message from the room's owner becomes an ``app.bsky.feed.post``: text
  as text, an image or MP4 video as native media (another video converted
  to MP4 first, see ``bridge.converted_video``), any other file as a link
  card. Text longer than one post becomes a thread.
- Redacting that message deletes everything made from it.
- Changing the room's name, topic, avatar or banner updates the profile.

Messages from those the owner allowed to post there (``bridge.posters``)
are published the same way, as the room's identity, and so are the
owner's posts made in another network's app, shown here by that
network's bridge bot (``bridge.posted_elsewhere``). Nobody else's
messages in the room are ever published, and nothing here
stores what was said: each record is written with a source pointing back
at the Matrix event or room it came from (see ``bridge.matrix_records``).
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote

from fastapi import Request

from bridge.atproto import cbor
from bridge.atproto.cid import CID
from bridge import converted_video
from bridge.commands import bot_mxid, message_addresses_bot, message_for_other_bot, message_is_aside, notice
from bridge.matrix_records import (
    EXTERNAL_EMBED_TYPE,
    MAX_THREAD_POSTS,
    MEDIA_MSGTYPES,
    POST_COLLECTION,
    PROFILE_COLLECTION,
    PROFILE_RKEY,
    RECORD_EMBED_TYPE,
    RECORD_WITH_MEDIA_EMBED_TYPE,
    external_url,
    media_filename,
    message_body,
    post_record_v6,
    post_source,
    post_text_v6,
    quoted_link_suffix_v6,
    reply_header_link,
    rich_post_parts_v6,
    social_reply_relation,
)
from bridge.encrypted_media import encrypted_file, hold
from bridge.media import VIDEO_MAX_BYTES, VIDEO_MIME_TYPE, animation_to_mp4, format_size, prepare_image
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE, is_chat_message
from bridge.msc4501_records import REPLY, classify
from bridge.pds import PdsError, Write
from bridge.post_lookup import PostRef, find_linked_post, locate_post_by_event
from bridge.post_counts import refresh_counts
from bridge.posted_elsewhere import posted_elsewhere_by
from bridge.posters import is_poster, poster_may_change
from bridge.profile_sync import PINNED_EVENTS_STATE_TYPE, sync_profile_record
from bridge.repository import Account, BlobRow, PublishedMedia
from bridge.synapse_client import SynapseError
from bridge.third_party import may_use_bridge
from bridge.video_conversion import is_video, playable

logger = logging.getLogger(__name__)

# Bookkeeping that ties a repost's Profile Room card to the event that
# caused it, in both directions (see bridge.interactions.send_repost).
EVENT_CARD_KEY = "event_card"
CARD_SOURCE_KEY = "card_source"
# A 🔁 whose repost a sibling bridge's card had already made (see
# bridge.interactions._card_for_sibling_repost): the reaction, to that card.
REPOST_VIA_KEY = "repost_via"


def _aspect_ratio(width: Any, height: Any) -> dict[str, int] | None:
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        return {"width": width, "height": height}
    return None


def _blob_ref(cid: CID, mime_type: str, size: int) -> dict[str, Any]:
    return {"$type": "blob", "ref": cid, "mimeType": mime_type, "size": size}


async def _converted_embed(
    request: Request, account: Account, event: dict, mp4: str, mp4_info: dict
) -> dict[str, Any] | None:
    """A native video embed of ``mp4``, a converted copy of the event's
    video. ``None`` if it can't be fetched or is too large."""
    try:
        download = await request.app.state.synapse.download_media(mp4)
    except SynapseError:
        logger.warning("Could not download converted video %s", mp4, exc_info=True)
        return None
    if download is None or not download.content or len(download.content) > VIDEO_MAX_BYTES:
        return None
    data = download.content
    cid = CID.for_raw(data)
    await request.app.state.repository.add_blob(
        BlobRow(account.did, str(cid), mp4, VIDEO_MIME_TYPE, len(data), event["event_id"])
    )
    embed: dict[str, Any] = {"$type": "app.bsky.embed.video", "video": _blob_ref(cid, VIDEO_MIME_TYPE, len(data))}
    # The copy's own dimensions, else the original's (the same picture).
    info = (event.get("content") or {}).get("info")
    info = info if isinstance(info, dict) else {}
    ratio = _aspect_ratio(mp4_info.get("w"), mp4_info.get("h")) or _aspect_ratio(info.get("w"), info.get("h"))
    if ratio:
        embed["aspectRatio"] = ratio
    return embed


async def _build_embed(
    request: Request, account: Account, event: dict, *, native_only: bool = False
) -> dict[str, Any] | None:
    """The embed for a media message, with whatever it refers to (a blob,
    a published file) recorded. ``None`` if the media can't be used, in
    which case the owner has been told why.

    ``native_only`` (for media someone else posted, as on a repost card):
    only an image or video Bluesky shows itself, never a link to the file,
    and ``None`` without a word to the room if there is none."""

    async def refuse(message: str) -> None:
        if not native_only:
            await notice(request, room_id, message)

    config = request.app.state.config
    synapse = request.app.state.synapse
    repository = request.app.state.repository
    room_id = event["room_id"]
    event_id = event["event_id"]
    content = event.get("content") or {}
    mxc = content.get("url")
    if not isinstance(mxc, str) or "file" in content:
        if not native_only and encrypted_file(content) is not None:
            # Waits for a decrypted copy, asked for once for every bridge
            # (or by a bridge before this one): said nothing about here.
            hold(request.app)
            return None
        await refuse("That attachment is encrypted, so I can't publish it.")
        return None
    new_post = not native_only and converted_video.is_new_post(event)
    known_unusable = False
    if is_video(content):
        # A copy converted to MP4 before (here or by another bridge).
        known = await converted_video.known_copy(request.app, mxc)
        if known is not None:
            embed = await _converted_embed(request, account, event, *known)
            if embed is not None:
                return embed
            known_unusable = True  # the original goes out, with the notice if new
            if new_post:
                converted_video.known_unusable(event_id)
    try:
        download = await synapse.download_media(mxc)
    except SynapseError:
        logger.warning("Could not download %s", mxc, exc_info=True)
        download = None
    if download is None:
        await refuse("I couldn't fetch that attachment, so it wasn't published.")
        return None
    info = content.get("info") if isinstance(content.get("info"), dict) else {}
    mime_type = (info.get("mimetype") or download.content_type).split(";", 1)[0].strip().lower()
    filename = media_filename(event)
    data = download.content

    if content.get("msgtype") == "m.image" or mime_type.startswith("image/"):
        # An animation (a GIF, say) as a looping video: Bluesky shows
        # images only as stills. Without ffmpeg, the image as it is.
        animation = await animation_to_mp4(data)
        if animation is not None:
            try:
                video_mxc = await synapse.upload_media(
                    animation.data, VIDEO_MIME_TYPE, filename.rsplit(".", 1)[0] + ".mp4", as_user_id=bot_mxid(config)
                )
            except SynapseError:
                logger.warning("Could not store the video made from %s; publishing it as an image", event_id, exc_info=True)
            else:
                cid = CID.for_raw(animation.data)
                await repository.add_blob(
                    BlobRow(account.did, str(cid), video_mxc, VIDEO_MIME_TYPE, len(animation.data), event_id)
                )
                gif: dict[str, Any] = {
                    "$type": "app.bsky.embed.video",
                    "video": _blob_ref(cid, VIDEO_MIME_TYPE, len(animation.data)),
                    "presentation": "gif",
                }
                ratio = _aspect_ratio(animation.width, animation.height)
                if ratio:
                    gif["aspectRatio"] = ratio
                return gif
        image = await prepare_image(data)
        if image is not None:
            if image.reencoded:
                try:
                    mxc = await synapse.upload_media(
                        image.data, image.mime_type, filename, as_user_id=bot_mxid(config)
                    )
                except SynapseError:
                    logger.warning("Could not store re-encoded image for %s", event_id, exc_info=True)
                    await refuse("I couldn't prepare that image, so it wasn't published.")
                    return None
            cid = CID.for_raw(image.data)
            await repository.add_blob(BlobRow(account.did, str(cid), mxc, image.mime_type, len(image.data), event_id))
            entry: dict[str, Any] = {"alt": "", "image": _blob_ref(cid, image.mime_type, len(image.data))}
            ratio = _aspect_ratio(image.width, image.height)
            if ratio:
                entry["aspectRatio"] = ratio
            return {"$type": "app.bsky.embed.images", "images": [entry]}
        # Not decodable as an image after all: fall through to a link.

    if content.get("msgtype") == "m.video" and mime_type == VIDEO_MIME_TYPE and len(data) <= VIDEO_MAX_BYTES:
        cid = CID.for_raw(data)
        await repository.add_blob(BlobRow(account.did, str(cid), mxc, VIDEO_MIME_TYPE, len(data), event_id))
        embed: dict[str, Any] = {"$type": "app.bsky.embed.video", "video": _blob_ref(cid, VIDEO_MIME_TYPE, len(data))}
        ratio = _aspect_ratio(info.get("w"), info.get("h"))
        if ratio:
            embed["aspectRatio"] = ratio
        return embed

    if native_only:
        return None
    if new_post and is_video(content) and not playable("bluesky", mime_type) and not known_unusable:
        # Converted to MP4 first (in the background, then published again),
        # or published as it is, with a word in its thread.
        size = info.get("size") if isinstance(info.get("size"), int) else len(data)
        if converted_video.hold(request.app, event, source_mxc=mxc, mime=mime_type, size=size):
            return None
    # No native form: link to the file, served by the bridge itself. The
    # card's title (the filename) is filled in from the event whenever the
    # record is built, so it is not kept here.
    await repository.publish_media(PublishedMedia(mxc, event_id))
    server_name, _, media_id = mxc.removeprefix("mxc://").partition("/")
    base = request.app.state.pds.hosting_base_url(account)  # the address hosting this account
    return {
        "$type": EXTERNAL_EMBED_TYPE,
        "external": {
            "uri": f"{base}/media/{quote(server_name, safe='')}/{quote(media_id, safe='')}",
            "description": f"{mime_type} · {format_size(len(data))}",
        },
    }


async def publish_event_as_posts(
    request: Request,
    account: Account,
    event: dict,
    *,
    reply_to: PostRef | None = None,
    quote: PostRef | dict[str, str] | None = None,
    offset: int = 0,
    reply_header: dict[str, Any] | None = None,
) -> list[dict[str, str]] | None:
    """Publish a Matrix message as a post by ``account`` -- or a thread of
    posts, if its text is longer than one -- and return a reference to
    each. ``None`` if nothing was published, in which case the sender has
    been told why (unless there was simply nothing to say).

    ``reply_to`` makes it a reply to that post. ``quote`` (a post, or a
    strong reference to one) makes it a quote-post of that post. ``offset``
    skips that many leading characters of the text (a command word). An
    MSC4501 quote or cross-posted reply says what its poster wrote
    (``post_record_v6``).

    Without ``quote``, a link to a post in the text quotes that post, as
    the Bluesky app does with a pasted post link; the link is dropped from
    the text if it comes last.

    ``reply_header`` heads it "↩ In reply to X's post": the ``reply_to`` a
    v5 record keeps (see ``bridge.matrix_records``).
    """
    repository = request.app.state.repository
    room_id = event["room_id"]
    event_id = event["event_id"]
    content = event.get("content") or {}
    quoted = quote.strong_ref() if isinstance(quote, PostRef) else quote
    trailing = None
    text = post_text_v6(event, offset=offset)
    if quoted is None and text:
        linked = await find_linked_post(request.app, text)
        if linked is not None:
            _url, quoted = linked
            # The same test the record runs whenever it is rebuilt, so the
            # two can't disagree.
            trailing = quoted_link_suffix_v6(event, offset=offset, quoted=quoted["uri"])
    drop_link_to = quoted["uri"] if trailing is not None else None
    parts = rich_post_parts_v6(event, offset=offset, trailing=trailing, reply_to=reply_header)
    if parts is None:
        if content.get("msgtype") != "m.text":  # an empty text message is just ignored
            await notice(request, room_id, "That kind of message can't be published to Bluesky.")
        return None
    if len(parts) > MAX_THREAD_POSTS:
        await notice(
            request,
            room_id,
            f"That would take a thread of {len(parts)} posts; the limit is {MAX_THREAD_POSTS}, so it wasn't published.",
        )
        return None
    embed = None
    if content.get("msgtype") in MEDIA_MSGTYPES:
        embed = await _build_embed(request, account, event)
        if embed is None:
            return None
    if quoted is not None:
        record_embed = {"$type": RECORD_EMBED_TYPE, "record": quoted}
        embed = {"$type": RECORD_WITH_MEDIA_EMBED_TYPE, "record": record_embed, "media": embed} if embed else record_embed

    # One post, or a thread: each further piece replies to the one before.
    pds = request.app.state.pds
    writes: list[Write] = []
    refs: list[dict[str, str]] = []
    root_ref = reply_to.root_ref() if reply_to is not None else None
    parent_ref = reply_to.strong_ref() if reply_to is not None else None
    for index in range(len(parts)):
        reply = {"root": root_ref, "parent": parent_ref} if parent_ref is not None else None
        part_embed = embed if index == 0 else None
        record = post_record_v6(
            event,
            part=index,
            embed=part_embed,
            reply=reply,
            offset=offset,
            drop_link_to=drop_link_to,
            reply_to=reply_header,
        )
        if record is None:
            return None
        rkey = pds.next_record_key()
        writes.append(
            Write(
                "create",
                POST_COLLECTION,
                rkey,
                record,
                source=post_source(
                    room_id,
                    event_id,
                    part=index,
                    embed=part_embed,
                    reply=reply,
                    offset=offset,
                    drop_link_to=drop_link_to,
                    reply_to=reply_header,
                ),
                matrix_event_id=event_id,
            )
        )
        parent_ref = {
            "uri": f"at://{account.did}/{POST_COLLECTION}/{rkey}",
            "cid": str(CID.for_cbor(cbor.encode(record))),
        }
        root_ref = root_ref or parent_ref
        refs.append(parent_ref)
    try:
        await pds.apply_writes(account.did, writes)
    except PdsError as exc:
        logger.warning("Publishing %s for %s failed: %s", event_id, account.did, exc.message)
        await repository.forget_media_for_event(event_id)
        await notice(request, room_id, "Couldn't publish that to Bluesky.")
        return None
    logger.info("Published %s as %d post(s) for %s", event_id, len(writes), account.did)
    await converted_video.after_publish(request.app, room_id, event_id)
    # A reply to or quote of a mirrored post changes its counts.
    quoted = quote.get("uri") if isinstance(quote, dict) else getattr(quote, "uri", None)
    for subject in (reply_to.uri if reply_to else None, quoted):
        refresh_counts(request.app, subject)
    return refs


async def maybe_publish_profile_post(request: Request, event: dict) -> bool:
    """Returns True if this was the owner's message in a Profile Room, or
    an allowed poster's (``bridge.posters``), handled whether or not it
    could be published."""
    if event.get("type") != "m.room.message":
        return False
    room_id = event.get("room_id", "")
    event_id = event.get("event_id", "")
    repository = request.app.state.repository
    account = await repository.get_account_for_profile_room(room_id)
    if account is None or not event_id:
        return False
    sender = event.get("sender", "")
    if sender != account.matrix_user_id and not await is_poster(repository, account, sender, config=request.app.state.config):
        # Or the owner's own post, made in another network's app and shown
        # here by that network's bridge bot (bridge.posted_elsewhere): it
        # goes out as the owner's, through every check below.
        if not posted_elsewhere_by(request.app.state.config, event, account.matrix_user_id):
            return False
    if not await may_use_bridge(request.app, account.matrix_user_id):
        return True  # a user of another homeserver whose access was taken away: parked (with their posters)
    # Belt and braces: the command handler runs first and consumes these,
    # but a message meant for the bot must never go out as a post.
    content = event.get("content") or {}
    if message_addresses_bot(content, request.app.state.config):
        return True
    if message_for_other_bot(content, request.app.state.config):
        return True  # a command for another bot sharing the room
    if message_is_aside(content, request.app.state.config):
        return True  # "] ...": said in the room, not posted
    if is_chat_message(content):
        return True  # said in the Profile Room's chat, not posted
    if "m.relates_to" in content or "m.new_content" in content:
        # An edit must not post its "* new text" fallback as a new post.
        # (A reply to a post is handled before this, in
        # bridge.interactions; one that reaches here -- a rich reply or a
        # thread message -- answers something that isn't a post, such as
        # someone else's message, and so is conversation, not a post.)
        return True
    if await repository.get_records_for_event(event_id):
        return True  # a transaction Synapse delivered twice
    relation = social_reply_relation(content)
    if relation is None:
        await publish_event_as_posts(request, account, event)
        return True
    # A reply made through another bridge (its widget, say), to a post on
    # its network -- or to a Bluesky post, which is then answered natively.
    target = await locate_post_by_event(
        request.app, str(relation.get("room_id") or ""), str(relation.get("event_id") or ""), last_part=True
    )
    if target is not None:
        # The feed copy of a reply the client also sends in the post's
        # thread: only one of the two is published.
        if not await reply_twin_published(request, account, target.uri, event):
            await publish_event_as_posts(request, account, event, reply_to=target)
        return True
    kept = None if reply_header_link(event) else await original_link(request, relation)
    await publish_event_as_posts(request, account, event, reply_header={"link": kept} if kept else {})
    return True


# A reply made through an MSC4501 client comes twice: in the answered post's
# thread, and as a cross-posted reply (a feed copy) in the Profile Room.
# The two are the same reply if they say the same, or were sent this close
# together.
REPLY_PAIR_SECONDS = 120


def _reply_words(content: dict[str, Any]) -> str:
    record = classify(content)
    text = record.text if record.kind == REPLY else message_body(content)
    return " ".join(text.split())


async def reply_twin_published(request: Request, account: Account, parent_uri: str, event: dict) -> bool:
    """Whether the other copy of the reply ``event`` (a thread reply, or a
    cross-posted reply) to post ``parent_uri`` was published already, by
    ``account``. Read from the account's own replies to that post, and the
    Matrix messages they were made from: whichever copy comes first wins."""
    app = request.app
    feed = classify(event.get("content") or {}).kind == REPLY
    words = _reply_words(event.get("content") or {})
    ts = int(event.get("origin_server_ts") or 0)
    checked = {event.get("event_id")}
    for row in await app.state.repository.list_records(account.did):
        if row.collection != POST_COLLECTION or not row.matrix_event_id or row.matrix_event_id in checked:
            continue
        try:
            source = json.loads(row.source)
        except ValueError:
            continue
        reply = source.get("reply") if isinstance(source, dict) else None
        if source.get("kind") != "matrix_post" or int(source.get("part", 0)) or not isinstance(reply, dict):
            continue
        if (reply.get("parent") or {}).get("uri") != parent_uri:
            continue
        checked.add(row.matrix_event_id)
        try:
            other = await app.state.synapse.get_event(
                str(source.get("room_id") or ""), row.matrix_event_id, as_user_id=bot_mxid(app.state.config)
            )
        except SynapseError:
            other = None
        if other is None:
            continue
        other_content = other.get("content") or {}
        if (classify(other_content).kind == REPLY) == feed:
            continue  # two replies of the same kind are two replies
        other_ts = other.get("origin_server_ts")
        if _reply_words(other_content) == words or (
            isinstance(other_ts, int) and abs(other_ts - ts) <= REPLY_PAIR_SECONDS * 1000
        ):
            return True
    return False


async def original_link(request: Request, relation: dict[str, Any]) -> str | None:
    """The ``external_url`` of the event an MSC4501 relation points at (as
    the bridges set it on the posts they mirror), if the bot can read it."""
    room_id, event_id = relation.get("room_id"), relation.get("event_id")
    if not isinstance(room_id, str) or not isinstance(event_id, str) or not room_id or not event_id:
        return None
    try:
        original = await request.app.state.synapse.get_event(
            room_id, event_id, as_user_id=bot_mxid(request.app.state.config)
        )
    except SynapseError:
        return None
    return external_url(original) if original else None



_LIKE_COLLECTION = "app.bsky.feed.like"
_REPOST_COLLECTION = "app.bsky.feed.repost"


def _subject_uri(row) -> str | None:
    """The post a like or repost record is about, from its stored copy."""
    try:
        subject = (json.loads(row.source).get("record") or {}).get("subject") or {}
    except (ValueError, AttributeError):
        return None
    uri = subject.get("uri") if isinstance(subject, dict) else None
    return uri if isinstance(uri, str) else None

async def maybe_handle_redaction(request: Request, event: dict) -> bool:
    """Returns True if this redacted an event records were made from (and
    they, and any media published for them, are gone)."""
    if event.get("type") != "m.room.redaction":
        return False
    # Top-level in older room versions, inside content from v11.
    redacted_id = event.get("redacts") or (event.get("content") or {}).get("redacts")
    if not redacted_id:
        return False
    repository = request.app.state.repository
    # A repost can be undone by redacting either the reaction/command that
    # made it or the card it left in the Profile Room.
    card_of = await repository.get_value(f"{CARD_SOURCE_KEY}:{redacted_id}")
    # An allowed poster deletes only what came from their own messages.
    sender = event.get("sender", "")
    room_account = await repository.get_account_for_profile_room(event.get("room_id", ""))
    if room_account is not None and await is_poster(repository, room_account, sender, config=request.app.state.config):
        if not await poster_may_change(request.app, room_account, sender, card_of or redacted_id):
            return True
    card = await repository.get_value(f"{EVENT_CARD_KEY}:{card_of or redacted_id}")
    if card_of:
        redacted_id = card_of
    elif card:
        card_room, _, card_event = card.partition("|")
        try:
            await request.app.state.synapse.redact_event(
                card_room, card_event, as_user_id=bot_mxid(request.app.state.config)
            )
        except SynapseError:
            logger.info("Could not redact repost card %s", card_event, exc_info=True)
    rows = await repository.get_records_for_event(redacted_id)
    await repository.forget_media_for_event(redacted_id)
    if not rows:
        # A 🔁 whose repost came from a sibling bridge's card: undoing the
        # reaction, or this bridge's card for it, undoes that repost too.
        via = await repository.get_value(f"{REPOST_VIA_KEY}:{redacted_id}")
        if via:
            rows = [row for row in await repository.get_records_for_event(via) if row.collection == _REPOST_COLLECTION]
    if not rows:
        return False
    did = rows[0].did
    for row in rows:
        if row.collection in (_LIKE_COLLECTION, _REPOST_COLLECTION):
            refresh_counts(request.app, _subject_uri(row))
    try:
        await request.app.state.pds.apply_writes(did, [Write("delete", row.collection, row.rkey) for row in rows])
    except PdsError as exc:
        # Already gone: a fetch can notice the redaction before this does.
        logger.info("Deleting records of %s after redaction of %s: %s", did, redacted_id, exc.message)
    else:
        logger.info("Deleted %d record(s) of %s: Matrix event %s was redacted", len(rows), did, redacted_id)
    await refresh_pin(request, did, redacted_id)
    return True


async def refresh_pin(request: Request, did: str, event_id: str) -> None:
    """If the profile's pinned post was made from ``event_id``, work it out
    again: a redacted post stays in the room's pinned list (clients keep the
    ID), so another is chosen; a republished one is a new post to point at."""
    repository = request.app.state.repository
    row = await repository.get_record(did, PROFILE_COLLECTION, PROFILE_RKEY)
    if row is None or (json.loads(row.source).get("pinned") or {}).get("event_id") != event_id:
        return
    account = await repository.get_account(did)
    if account is None:
        return
    try:
        await sync_profile_record(request.app, account)
    except (SynapseError, PdsError):
        logger.warning("Could not update profile record for %s", did, exc_info=True)


_PROFILE_STATE_TYPES = (
    "m.room.name",
    "m.room.topic",
    "m.room.avatar",
    PROFILE_BANNER_STATE_TYPE,
    PINNED_EVENTS_STATE_TYPE,
)


async def maybe_handle_profile_room_state(request: Request, event: dict) -> bool:
    """Returns True if this was a name, topic, avatar, banner or pinned
    events change in a Profile Room."""
    if event.get("type") not in _PROFILE_STATE_TYPES or event.get("state_key") != "":
        return False
    account = await request.app.state.repository.get_account_for_profile_room(event.get("room_id", ""))
    if account is None:
        return False
    try:
        await sync_profile_record(request.app, account)
    except (SynapseError, PdsError):
        logger.warning("Could not update profile record for %s", account.did, exc_info=True)
    return True
