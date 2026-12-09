"""Videos Bluesky can't play, published as an MP4 converted once and shared.

Bluesky's video embed takes MP4 only. A new post (or reply, or quote)
whose video is in another format (WebM, QuickTime) is converted to MP4
when it's no larger than ``bridge.video_conversion_max_mb``, and published
with that copy as a native video. Otherwise, or if conversion fails, it is
published as today (a link card to the file), and the bot says once, in
the post's thread, that people on Bluesky may not be able to watch it.

The bridges listed in ``encrypted_media.bridges`` share one converted copy,
taking turns in that order (see ``bridge.video_conversion`` for the
announcement they share). This one waits ``wait_seconds`` per place in the
list, then reads the post's announcements: a finished copy is used, a
failed one means the original goes out, and one in progress is waited for
(10 minutes at most). With none, it converts the video itself and
announces the result.

Edits never convert anything: they use a copy already known, or the
original. Bookkeeping is in the key-value store: "source mxc -> MP4 mxc"
(``RECORD_KEY``), the MP4's size and dimensions, and which posts got the
notice.
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import FastAPI, Request

from bridge import video_conversion
from bridge.commands import bot_mxid, is_own_bot
from bridge.encrypted_media import _bridges, _current_event, _published, _rank, _replay
from bridge.follows import run_in_background
from bridge.matrix_records import media_filename
from bridge.synapse_client import SynapseError
from bridge.video_conversion import ANNOUNCE_TYPE, RECORD_KEY

logger = logging.getLogger(__name__)

NETWORK = "bluesky"
# How long a post waits on another bridge's conversion in progress.
WAIT_FOR_SIBLING_SECONDS = 600
_INFO_KEY = RECORD_KEY + ":info"
_NOTICE_KEY = "converted_video_notice:{}"

# Posts this process is converting or waiting on.
_busy: set[str] = set()
# Posts being published with their original video (no copy to be had).
_original: set[str] = set()
# Posts whose thread gets the notice once they're published.
_notice_due: set[str] = set()
# Posts waiting on a sibling's announcement, resolved by the live handler.
_waiting: dict[str, asyncio.Future] = {}


def max_mb(app: FastAPI) -> float | int | None:
    return getattr(app.state.config.bridge, "video_conversion_max_mb", 0)


async def known_copy(app: FastAPI, source_mxc: str) -> tuple[str, dict] | None:
    """The converted MP4 of ``source_mxc`` and its ``info``, if one is known."""
    repository = app.state.repository
    mp4 = await repository.get_value(RECORD_KEY.format(source_mxc))
    if not isinstance(mp4, str) or not mp4.startswith("mxc://"):
        return None
    try:
        info = json.loads(await repository.get_value(_INFO_KEY.format(source_mxc)) or "{}")
    except ValueError:
        info = {}
    return mp4, info if isinstance(info, dict) else {}


async def _remember(app: FastAPI, source_mxc: str, mp4: str, info: dict | None) -> None:
    repository = app.state.repository
    await repository.set_value(RECORD_KEY.format(source_mxc), mp4)
    if isinstance(info, dict) and info:
        await repository.set_value(_INFO_KEY.format(source_mxc), json.dumps(info))


def is_new_post(event: dict) -> bool:
    """Whether ``event`` is the new message the transaction is handling,
    not an edit (whose synthetic event isn't the one being handled)."""
    current = _current_event.get()
    if not current or current.get("type") != "m.room.message" or not event.get("event_id"):
        return False
    return current.get("event_id") == event.get("event_id") and "m.new_content" not in (current.get("content") or {})


def hold(app: FastAPI, event: dict, *, source_mxc: str, mime: str, size: int) -> bool:
    """Called by a publishing path with a new post's video Bluesky can't
    play. True if it waits for a converted copy (made in the background);
    False if it goes out as it is, with the notice in its thread."""
    post_id = event["event_id"]
    if post_id in _original:
        _notice_due.add(post_id)
        return False
    if not video_conversion.should_convert(NETWORK, mime, size, max_mb(app)):
        _notice_due.add(post_id)
        return False
    if post_id not in _busy:
        _busy.add(post_id)
        run_in_background(app, _convert_or_wait(app, event, source_mxc))
    return True


def known_unusable(event_id: str) -> None:
    """A known copy that can't be used: the original goes out, with the notice."""
    _notice_due.add(event_id)


async def after_publish(app: FastAPI, room_id: str, event_id: str) -> None:
    """A post was published: the notice in its thread, if it is due and
    wasn't sent before."""
    if event_id not in _notice_due:
        return
    _notice_due.discard(event_id)
    repository = app.state.repository
    key = _NOTICE_KEY.format(event_id)
    if await repository.get_value(key):
        return
    await repository.set_value(key, "1")
    root = await _thread_root(app, room_id, event_id)
    content = {
        "msgtype": "m.notice", "body": video_conversion.notice_text(NETWORK),
        "m.relates_to": {"rel_type": "m.thread", "event_id": root, "is_falling_back": True,
                         "m.in_reply_to": {"event_id": event_id}},
    }
    try:
        await app.state.synapse.send_message_event(room_id, content, as_user_id=bot_mxid(app.state.config))
    except SynapseError:
        logger.warning("Could not send a notice to %s", room_id, exc_info=True)


async def _thread_root(app: FastAPI, room_id: str, event_id: str) -> str:
    """The thread the notice goes in: the post's own thread if it is a
    reply in one (a thread can't start from an event in another), else a
    new one under the post."""
    try:
        post = await app.state.synapse.get_event(room_id, event_id, as_user_id=bot_mxid(app.state.config))
    except SynapseError:
        return event_id
    relation = ((post or {}).get("content") or {}).get("m.relates_to") or {}
    root = relation.get("event_id") if isinstance(relation, dict) and relation.get("rel_type") == "m.thread" else None
    return root if isinstance(root, str) and root else event_id


def _others(app: FastAPI) -> list[str]:
    config = app.state.config
    return [b for b in _bridges(app) if not is_own_bot(config, b)]


async def _announcements(app: FastAPI, room_id: str, post_id: str, source_mxc: str) -> list[dict]:
    """The other listed bridges' announcements about the post's video."""
    try:
        found = await app.state.synapse.get_relations(room_id, post_id, ANNOUNCE_TYPE, as_user_id=bot_mxid(app.state.config))
    except SynapseError:
        logger.info("Could not read the relations of %s", post_id, exc_info=True)
        return []
    others = set(_others(app))
    return [
        e for e in found
        if e.get("type") == ANNOUNCE_TYPE and e.get("sender") in others
        and (e.get("content") or {}).get("source_url") == source_mxc
    ]


def _url(content: dict) -> str | None:
    url = content.get("url")
    return url if isinstance(url, str) and url.startswith("mxc://") else None


async def _announce(
    app: FastAPI, room_id: str, post_id: str, source_mxc: str,
    *, url: str | None = None, info: dict | None = None, failed: bool = False,
) -> None:
    """Without ``url`` or ``failed``: a copy is being made."""
    content: dict = {"m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post_id}, "source_url": source_mxc}
    if url is not None:
        content["url"] = url
    if failed:
        content["failed"] = True
    if info:
        content["info"] = info
    try:
        await app.state.synapse.send_message_event(
            room_id, content, as_user_id=bot_mxid(app.state.config), event_type=ANNOUNCE_TYPE
        )
    except SynapseError:
        logger.warning("Could not announce the converted video of %s", post_id, exc_info=True)


async def _publish(app: FastAPI, event: dict, *, original: bool = False) -> None:
    """The post through the usual handlers again, with its copy now known
    (or ``original``: as it is, with the notice). Never published twice."""
    post_id = event["event_id"]
    if await _published(app, post_id):
        return
    if original:
        _original.add(post_id)
    else:
        _notice_due.discard(post_id)
    try:
        await _replay(app, event)
    finally:
        _original.discard(post_id)


async def _convert_or_wait(app: FastAPI, event: dict, source_mxc: str) -> None:
    room_id, post_id = event["room_id"], event["event_id"]
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _waiting[post_id] = future
    try:
        rank = _rank(app)
        if rank:
            await asyncio.sleep(rank * app.state.config.encrypted_media.wait_seconds)
        announces = await _announcements(app, room_id, post_id, source_mxc)
        done = next((e for e in announces if _url(e.get("content") or {})), None)
        if done is not None:
            content = done["content"]
            await _remember(app, source_mxc, _url(content), content.get("info"))
            await _publish(app, event)
            return
        if any((e.get("content") or {}).get("failed") is True for e in announces):
            await _publish(app, event, original=True)
            return
        if announces:
            # Another bridge is on it: its announcement comes live.
            try:
                result = await asyncio.wait_for(asyncio.shield(future), WAIT_FOR_SIBLING_SECONDS)
            except asyncio.TimeoutError:
                logger.info("No converted video of %s came in time; publishing the original", post_id)
                result = {}
            usable = _url(result) is not None and result.get("source_url") == source_mxc
            await _publish(app, event, original=not usable)
            return
        await _convert(app, event, source_mxc)
    except Exception:
        logger.exception("Converting the video of %s failed", post_id)
    finally:
        _busy.discard(post_id)
        if _waiting.get(post_id) is future:
            del _waiting[post_id]


async def _convert(app: FastAPI, event: dict, source_mxc: str) -> None:
    """Convert the video here, share the copy, and publish the post."""
    room_id, post_id = event["room_id"], event["event_id"]
    synapse = app.state.synapse
    if _others(app):
        await _announce(app, room_id, post_id, source_mxc)
    try:
        download = await synapse.download_media(source_mxc)
    except SynapseError:
        logger.warning("Could not download %s to convert it", source_mxc, exc_info=True)
        download = None
    converted = await video_conversion.convert_to_mp4(download.content) if download is not None else None
    mp4 = None
    if converted is not None:
        try:
            mp4 = await synapse.upload_media(
                converted.data, video_conversion.MP4, video_conversion.mp4_filename(media_filename(event)),
                as_user_id=bot_mxid(app.state.config),
            )
        except SynapseError:
            logger.warning("Could not upload the converted video of %s", post_id, exc_info=True)
    if mp4 is None:
        await _announce(app, room_id, post_id, source_mxc, failed=True)
        await _publish(app, event, original=True)
        return
    await _remember(app, source_mxc, mp4, converted.info())
    await _announce(app, room_id, post_id, source_mxc, url=mp4, info=converted.info())
    await _publish(app, event)


async def maybe_handle_converted_video(request: Request, event: dict) -> bool:
    """Returns True if this was a converted video announcement: another
    listed bridge's is remembered, and a post waiting on it published."""
    if event.get("type") != ANNOUNCE_TYPE:
        return False
    app = request.app
    sender = event.get("sender", "")
    if sender not in _bridges(app) or is_own_bot(app.state.config, sender):
        return True
    content = event.get("content") or {}
    post_id = (content.get("m.relates_to") or {}).get("event_id")
    source, url = content.get("source_url"), _url(content)
    if url is not None and isinstance(source, str) and source.startswith("mxc://"):
        await _remember(app, source, url, content.get("info"))
    future = _waiting.get(post_id) if isinstance(post_id, str) else None
    if future is not None and not future.done() and (url is not None or content.get("failed") is True):
        future.set_result(content)
    return True
