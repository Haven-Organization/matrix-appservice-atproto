"""Reposts made through another bridge sharing the Profile Room.

When the owner reposts a fediverse or Nostr post, the bridge for that
network leaves a repost card in their Profile Room (MSC4501): a message
from its bot on the owner's behalf (``com.beeper.per_message_profile``
naming the owner), with an ``org.matrix.msc4501.social.relates_to`` repost
relation, the reposted post's text in ``org.matrix.msc4501.social.body``,
a preview image or video, and -- ideally -- the original's web address in
``external_url``.

Such a card, from one of ``appservice.other_bot_users`` (or the owner),
becomes the following; so does one made by, or on behalf of, someone the
owner allowed to post as the room's identity (``bridge.posters``):

- a native repost, if what it reposts is a Bluesky post -- one in Matrix,
  or one ``external_url`` links to on the web. For an MSC4501 quote
  (``bridge.msc4501_records.classify``) it is a quote-post of it instead,
  saying what the poster wrote, with the quote's own attachment;
- otherwise a post of the owner's, as the Nostr bridge's: "🔁 reposted
  X's post:", the post's text, and "RT: <link>" to the original as the
  last line (``repost_card_record_v5``), led by what the poster wrote
  for a quote. An image or video Bluesky can
  show, from the card or the post it reposts, is embedded; without one, a
  link card to the original. A card made through a bridge's widget is
  often plain text, the media only in the relation's inline copy of the
  reposted post (``content``), or only in that post itself; and a reposted
  post may itself be a repost, its media one level further in.

A card without ``external_url`` takes it from the reposted event itself,
which the bridges mirror with one, if the bot can read it (a world-readable
Remote User Room). Without any address the post goes out unlinked, if it
has media or text to show.
Redacting the card (the other bridge does, when the repost is undone)
removes what was made from it, like any other published event.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import Request

from bridge.commands import bot_mxid
from bridge.follows import now_timestamp
from bridge.interactions import has_record_of
from bridge.matrix_records import (
    POST_COLLECTION,
    external_url,
    repost_card_record_v5,
    repost_card_source,
    repost_relation,
)
from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD
from bridge.msc4501_records import QUOTE, classify
from bridge.pds import PdsError, Write
from bridge.post_lookup import find_linked_post, locate_post_by_event
from bridge.post_counts import refresh_counts
from bridge.post_mirroring import REPOST_COLLECTION
from bridge.posters import is_poster
from bridge.profile_posts import _build_embed, original_link, publish_event_as_posts
from bridge.repository import Account
from bridge.synapse_client import SynapseError
from bridge.third_party import may_use_bridge

logger = logging.getLogger(__name__)

_MEDIA_MSGTYPES = ("m.image", "m.video")


async def _media_message(request: Request, event: dict, relation: dict[str, Any]) -> dict | None:
    """The message whose image or video the card shows: the card itself,
    or else the reposted post -- its inline copy in the relation, or the
    event, if the bot can read it -- or, that being a repost too, the post
    it reposts. Returned as the card (its room and ID, so whatever is
    published for it goes when the card does) with that content."""
    if (event.get("content") or {}).get("msgtype") in _MEDIA_MSGTYPES:
        return event
    reposted = relation.get("content")
    if not isinstance(reposted, dict):
        room_id, event_id = relation.get("room_id"), relation.get("event_id")
        if isinstance(room_id, str) and isinstance(event_id, str) and room_id and event_id:
            try:
                original = await request.app.state.synapse.get_event(
                    room_id, event_id, as_user_id=bot_mxid(request.app.state.config)
                )
            except SynapseError:
                original = None
            reposted = (original or {}).get("content")
    for _ in range(2):
        if not isinstance(reposted, dict):
            return None
        if reposted.get("msgtype") in _MEDIA_MSGTYPES:
            return {"room_id": event["room_id"], "event_id": event["event_id"], "content": reposted}
        inner = repost_relation(reposted)
        reposted = inner.get("content") if inner else None
    return None


async def _repost(request: Request, account: Account, subject: dict[str, str], event_id: str) -> None:
    if await has_record_of(request, account, REPOST_COLLECTION, subject["uri"]):
        return
    pds = request.app.state.pds
    record = {"$type": REPOST_COLLECTION, "subject": subject, "createdAt": now_timestamp()}
    await pds.apply_writes(
        account.did, [Write("create", REPOST_COLLECTION, pds.next_record_key(), record, matrix_event_id=event_id)]
    )
    logger.info("%s reposted %s (card %s)", account.did, subject["uri"], event_id)
    refresh_counts(request.app, subject["uri"])


async def maybe_publish_repost_card(request: Request, event: dict) -> bool:
    """Returns True if this was a repost card in a Profile Room made for
    its owner by another bridge (handled, whether or not anything could be
    published from it)."""
    if event.get("type") != "m.room.message":
        return False
    content = event.get("content") or {}
    relation = repost_relation(content)
    if relation is None:
        return False
    app = request.app
    repository = app.state.repository
    room_id = event.get("room_id", "")
    event_id = event.get("event_id", "")
    sender = event.get("sender", "")
    account = await repository.get_account_for_profile_room(room_id)
    if account is None or not event_id:
        return False
    # The owner's cards, and those of anyone allowed to post as the room's
    # identity (bridge.posters), which then go out as that identity.
    reposter = sender
    if sender != account.matrix_user_id and not await is_poster(repository, account, sender, config=app.state.config):
        if sender not in app.state.config.appservice.other_bot_users:
            return False  # this bridge's own cards, or anyone else's message
        reposter = (content.get(PER_MESSAGE_PROFILE_FIELD) or {}).get("id")
        if reposter != account.matrix_user_id and not (
            isinstance(reposter, str) and await is_poster(repository, account, reposter, config=app.state.config)
        ):
            return True  # a card for someone else's repost
    if reposter != account.matrix_user_id and not await may_use_bridge(app, account.matrix_user_id):
        return True  # a poster's, while the owner's access is taken away: parked
    if await repository.get_records_for_event(event_id):
        return True  # a transaction Synapse delivered twice
    quote = classify(content).kind == QUOTE
    try:
        target = await locate_post_by_event(app, str(relation.get("room_id") or ""), str(relation.get("event_id") or ""))
        if target is not None:
            if quote:
                await publish_event_as_posts(request, account, event, quote=target)
            else:
                await _repost(request, account, target.strong_ref(), event_id)
            return True
        link = external_url(event)
        kept_link = None
        if link is None:
            kept_link = link = await original_link(request, relation)
        if link is not None:
            linked = await find_linked_post(app, link)
            if linked is not None:
                if quote:
                    await publish_event_as_posts(request, account, event, quote=linked[1])
                else:
                    await _repost(request, account, linked[1], event_id)
                return True
        media = None
        message = await _media_message(request, event, relation)
        if message is not None:
            media = await _build_embed(request, account, message, native_only=True)
        record = repost_card_record_v5(event, media=media, link=kept_link)
        source = repost_card_source(room_id, event_id, media=media, link=kept_link, v=5)
        if record is None:
            logger.info("Repost card %s has nothing to show (no address, media or text); not published", event_id)
            return True
        pds = app.state.pds
        await pds.apply_writes(
            account.did,
            [Write("create", POST_COLLECTION, pds.next_record_key(), record, source=source, matrix_event_id=event_id)],
        )
        logger.info("%s shared a repost of %s (card %s)", account.did, link or relation.get("event_id"), event_id)
    except PdsError as exc:
        logger.warning("Repost card %s for %s failed: %s", event_id, account.did, exc.message)
        await repository.forget_media_for_event(event_id)
    return True
