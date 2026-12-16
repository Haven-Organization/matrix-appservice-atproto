"""The widget's post buttons: reply, repost, quote and like.

The same routes and answers as matrix-appservice-activitypub's. What the
user can send in Matrix themselves, the widget sends through the widget
API as them, and the bridge publishes it as it does any of their events
(``bridge.interactions``, ``bridge.repost_cards``): a 👍 in a room they're
in, a thread reply there, a repost or quote record in a room of theirs.
These routes do the rest:

- ``POST /widget/api/post/mine`` ``{uris}``: per post, what the user
  already did to it (``like``, ``repost``: null or ``{events}``, the
  Matrix events (``{room_id, event_id}``) to redact to undo it;
  ``reactions``: ``[{key, events}]``, their other emoji on its Matrix
  copy), whether it takes emoji reactions (``reacts``: never, Bluesky has
  only likes) and, for one mirrored into Matrix, where (``room_id``,
  ``event_id``) and whether they are in that room (``member``).
- ``POST /widget/api/post/prepare`` ``{uri, purpose}``: makes sure the
  post is in Matrix, importing it if need be (without inviting the user),
  and says where, with its event (for a record of it) and the user's
  Profile Room. ``purpose`` "reply" needs any Bluesky identity; "repost"
  and "quote" need a Profile Room, as importing does.
- ``POST /widget/api/post/react`` ``{uri, key, undo?}``: a like straight
  on Bluesky, for a post the user won't react to in Matrix. It is a like
  record of their identity like any other, only made from no Matrix
  event, so ``mine`` knows of it.
- ``POST /widget/api/post/reply`` ``{uri, content}``: a reply where the
  user isn't in the post's room. The bot sends it in the post's thread
  with an MSC4144 per-message profile naming the user, and it is
  published as their reply, as if they had sent it.

The user's likes and reposts are their identity's own records (``records``),
each tied to the Matrix event it was made from, so nothing new is stored.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from bridge.commands import bot_mxid, import_needs_profile, may_import
from bridge.follows import now_timestamp
from bridge.identities import acting_account
from bridge.interactions import LIKE_COLLECTION, _bare_emoji
from bridge.matrix_records import POST_COLLECTION
from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD
from bridge.pds import PdsError, Write
from bridge.post_counts import refresh_counts
from bridge.post_lookup import PostRef, _cid_from_network, locate_post_by_uri
from bridge.post_mirroring import REPOST_COLLECTION, import_post
from bridge.profile_posts import EVENT_CARD_KEY, publish_event_as_posts
from bridge.repository import Account, RecordRow
from bridge.synapse_client import SynapseError
from bridge.widget import _session_user, require_local_user, require_room
from bridge.widget_answers import AnsweringRoute, said

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_local_user), Depends(require_room)], route_class=AnsweringRoute)

_MAX_URIS = 100
_MAX_BODY = 20000
_PURPOSES = ("reply", "repost", "quote")
_POST_URI_RE = re.compile(rf"^at://did:[a-z]+:[A-Za-z0-9._:%-]+/{re.escape(POST_COLLECTION)}/[A-Za-z0-9._:~-]{{1,512}}$")

_THUMBS_UP = "\U0001F44D"
_REPOST_EMOJI = "\U0001F501"


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Send a JSON object.")
    return body


def _uri(body: dict[str, Any]) -> str:
    uri = body.get("uri")
    if not isinstance(uri, str) or not _POST_URI_RE.match(uri):
        raise HTTPException(400, "uri must be the post's at:// address.")
    return uri


def _no_identity(config: Any) -> str:
    return f'You need a Bluesky identity to do that: run "{config.appservice.command_prefix}create profile".'


async def _acting(request: Request, user: str) -> Account:
    """The identity the user acts as outside their Profile Rooms."""
    account = await acting_account(request.app, user, "")
    if account is None:
        raise HTTPException(403, _no_identity(request.app.state.config))
    return account


async def _is_member(request: Request, user: str, room_id: str) -> bool:
    try:
        member = await request.app.state.synapse.get_room_state(
            room_id, "m.room.member", user, as_user_id=bot_mxid(request.app.state.config)
        )
    except SynapseError:
        return False
    return (member or {}).get("membership") == "join"


def _subject_uri(row: RecordRow) -> str | None:
    """The post a like or repost record is about, from its stored copy."""
    try:
        subject = (json.loads(row.source).get("record") or {}).get("subject") or {}
    except (ValueError, AttributeError):
        return None
    uri = subject.get("uri") if isinstance(subject, dict) else None
    return uri if isinstance(uri, str) else None


async def _records_about(request: Request, account: Account, collection: str, uris: set[str]) -> dict[str, list[RecordRow]]:
    """The account's likes or reposts (``collection``) of each of ``uris``."""
    found: dict[str, list[RecordRow]] = {}
    for row in await request.app.state.repository.list_records(account.did):
        if row.collection == collection:
            uri = _subject_uri(row)
            if uri in uris:
                found.setdefault(uri, []).append(row)
    return found


async def _event_in(request: Request, event_id: str, rooms: list[str]) -> str | None:
    """Which of ``rooms`` the event ``event_id`` is in: a record keeps its
    event but not the room, which is the post's (a reaction) or the
    identity's Profile Room (a repost card) for anything the widget made."""
    bot = bot_mxid(request.app.state.config)
    for room_id in dict.fromkeys(r for r in rooms if r):
        try:
            if await request.app.state.synapse.get_event(room_id, event_id, as_user_id=bot) is not None:
                return room_id
        except SynapseError:
            continue
    return None


async def _undo_events(request: Request, row: RecordRow, rooms: list[str]) -> list[dict[str, str]]:
    """The Matrix events whose redaction undoes the like or repost ``row``:
    the event it was made from and, for a repost made by a 🔁 or the
    ``repost`` command, the card it left in the Profile Room. None for one
    made without Matrix, which /post/react undoes."""
    events = []
    if row.matrix_event_id:
        room_id = await _event_in(request, row.matrix_event_id, rooms)
        if room_id:
            events.append({"room_id": room_id, "event_id": row.matrix_event_id})
        card = await request.app.state.repository.get_value(f"{EVENT_CARD_KEY}:{row.matrix_event_id}")
        if card:
            card_room, _, card_event = card.partition("|")
            if card_room and card_event:
                events.append({"room_id": card_room, "event_id": card_event})
    return events


async def _own_reactions(request: Request, user: str, post: PostRef) -> list[tuple[str, str]]:
    """The user's reactions (key, event ID) to the post's Matrix event."""
    try:
        relations = await request.app.state.synapse.get_relations(
            post.room_id, post.event_id, "m.annotation", as_user_id=bot_mxid(request.app.state.config)
        )
    except SynapseError:
        return []
    out = []
    for event in relations:
        relation = (event.get("content") or {}).get("m.relates_to") or {}
        key = relation.get("key")
        if event.get("type") == "m.reaction" and event.get("sender") == user and isinstance(key, str) and event.get("event_id"):
            out.append((key, event["event_id"]))
    return out


def _with_events(mine: dict[str, Any] | None, events: list[dict[str, str]]) -> dict[str, Any]:
    mine = mine or {"events": []}
    for event in events:
        if event not in mine["events"]:
            mine["events"].append(event)
    return mine


@router.post("/widget/api/post/mine")
async def post_mine(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uris = body.get("uris")
    if not isinstance(uris, list) or len(uris) > _MAX_URIS or not all(isinstance(u, str) for u in uris):
        raise HTTPException(400, "uris must be a list of posts.")
    uris = list(dict.fromkeys(uris))
    app = request.app
    posts: dict[str, dict[str, Any]] = {
        uri: {"like": None, "repost": None, "reactions": [], "reacts": False} for uri in uris
    }
    account = await acting_account(app, user, "")
    likes = await _records_about(request, account, LIKE_COLLECTION, set(uris)) if account else {}
    reposts = await _records_about(request, account, REPOST_COLLECTION, set(uris)) if account else {}
    rooms: dict[str, bool] = {}
    for uri in uris:
        mine = posts[uri]
        found = await locate_post_by_uri(app, uri)
        where = [found.room_id if found else "", (account.profile_room_id or "") if account else ""]
        for row in likes.get(uri, []):
            mine["like"] = _with_events(mine["like"], await _undo_events(request, row, where))
        for row in reposts.get(uri, []):
            mine["repost"] = _with_events(mine["repost"], await _undo_events(request, row, where))
        if found is None:
            continue
        if found.room_id not in rooms:
            rooms[found.room_id] = await _is_member(request, user, found.room_id)
        mine.update(room_id=found.room_id, event_id=found.event_id, member=rooms[found.room_id])
        if not rooms[found.room_id]:
            continue
        # Reactions in Matrix the records don't show: one still waiting
        # out bridge.repost_reaction_grace_seconds, and other emoji, which
        # stay in Matrix.
        for key, event_id in await _own_reactions(request, user, found):
            event = [{"room_id": found.room_id, "event_id": event_id}]
            bare = _bare_emoji(key)
            if bare == _THUMBS_UP:
                mine["like"] = _with_events(mine["like"], event)
            elif bare == _REPOST_EMOJI:
                mine["repost"] = _with_events(mine["repost"], event)
            elif not any(r["key"] == key for r in mine["reactions"]):
                mine["reactions"].append({"key": key, "events": event})
    return JSONResponse({"posts": posts}, headers={"Cache-Control": "no-store"})


async def _import(request: Request, uri: str) -> PostRef:
    """Imports the post, as ``import`` would but without inviting the user
    to its room (they act on it from the widget), and returns where it is
    now. A slow or failing homeserver is an error the widget can show."""
    try:
        found = await import_post(request.app, uri)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver rejected that action. Try again.") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(504, "The homeserver was too slow bringing that post in. Try again in a moment.") from exc
    if found is None:
        why = " ".join(said()[-1:])
        raise HTTPException(502, why or "Couldn't bring that post into Matrix.")
    return found


async def _post_in_matrix(request: Request, user: str, uri: str, purpose: str) -> PostRef:
    """Where the post is in Matrix, imported first if it isn't: for a reply
    with any identity, otherwise only for those who may import."""
    found = await locate_post_by_uri(request.app, uri)
    if found is not None:
        return found
    if purpose == "reply":
        await _acting(request, user)
    elif not await may_import(request.app, user):
        raise HTTPException(403, import_needs_profile(request.app.state.config))
    return await _import(request, uri)


def _thread_root(event: dict, event_id: str) -> str:
    """The thread a reply to ``event`` goes in: the one it is in, if any,
    otherwise its own."""
    relation = (event.get("content") or {}).get("m.relates_to") or {}
    root = relation.get("event_id")
    return root if relation.get("rel_type") == "m.thread" and isinstance(root, str) and root else event_id


@router.post("/widget/api/post/prepare")
async def post_prepare(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    purpose = body.get("purpose")
    if purpose not in _PURPOSES:
        raise HTTPException(400, "purpose must be reply, repost or quote.")
    found = await _post_in_matrix(request, user, uri, purpose)
    config = request.app.state.config
    bot = bot_mxid(config)
    synapse = request.app.state.synapse
    try:
        event = await synapse.get_event(found.room_id, found.event_id, as_user_id=bot)
    except SynapseError as exc:
        raise HTTPException(502, "Couldn't read that post from Matrix.") from exc
    if event is None:
        raise HTTPException(502, "Couldn't read that post from Matrix.")
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    sender = event.get("sender") or found.sender
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    displayname = profile.get("displayname") if isinstance(profile, dict) else None
    if not displayname:
        try:
            displayname = ((await synapse.get_room_state(found.room_id, "m.room.member", sender, as_user_id=bot)) or {}).get("displayname")
        except SynapseError:
            displayname = None
    acting = await acting_account(request.app, user, "")
    return JSONResponse({
        "room_id": found.room_id,
        "event_id": found.event_id,
        "thread_root": _thread_root(event, found.event_id),
        "member": await _is_member(request, user, found.room_id),
        # The post in Matrix, for a repost or quote record of it.
        "sender": sender,
        "displayname": displayname if isinstance(displayname, str) else "",
        "content": content,
        "via": [config.synapse.server_name],
        # Where the user's reposts go: their identity's Profile Room.
        "profile_room": acting.profile_room_id if acting is not None and acting.profile_room_id else None,
    })


async def _subject(request: Request, uri: str) -> dict[str, str]:
    """A strong reference to the post: its hash as mirrored, else as its
    own PDS has it now."""
    found = await locate_post_by_uri(request.app, uri)
    cid = found.cid if found is not None else ""
    if not cid:
        try:
            cid = await _cid_from_network(request.app, uri)
        except Exception:
            logger.info("Couldn't look up %s", uri, exc_info=True)
            cid = ""
    if not cid:
        raise HTTPException(502, "Couldn't reach that post on Bluesky right now.")
    return {"uri": uri, "cid": cid}


@router.post("/widget/api/post/react")
async def post_react(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    key = body.get("key")
    if not isinstance(key, str) or not key or len(key) > 300:
        raise HTTPException(400, "key must be an emoji.")
    if _bare_emoji(key) != _THUMBS_UP:
        raise HTTPException(400, "Bluesky only has likes: react in the post's Matrix room for anything else.")
    undo = bool(body.get("undo"))
    account = await _acting(request, user)
    pds = request.app.state.pds
    mine = (await _records_about(request, account, LIKE_COLLECTION, {uri})).get(uri, [])
    try:
        if undo:
            if mine:
                await pds.apply_writes(account.did, [Write("delete", row.collection, row.rkey) for row in mine])
                logger.info("%s unliked %s from the widget", account.did, uri)
        elif not mine:
            record = {"$type": LIKE_COLLECTION, "subject": await _subject(request, uri), "createdAt": now_timestamp()}
            await pds.apply_writes(account.did, [Write("create", LIKE_COLLECTION, pds.next_record_key(), record)])
            logger.info("%s liked %s from the widget", account.did, uri)
    except PdsError as exc:
        raise HTTPException(502, exc.message) from exc
    if undo or not mine:
        refresh_counts(request.app, uri)
    return JSONResponse({"ok": True})


_MEDIA_MSGTYPES = {"m.image", "m.video", "m.audio"}


def _reply_media(media: Any) -> dict[str, Any] | None:
    """The file the composer attached (uploaded by the user's client): its
    msgtype, mxc and info, or None. Only what an outgoing post can carry."""
    if not isinstance(media, dict):
        return None
    msgtype, url = media.get("msgtype"), media.get("url")
    if msgtype not in _MEDIA_MSGTYPES or not isinstance(url, str) or not url.startswith("mxc://") or len(url) > 255:
        raise HTTPException(400, "That attachment can't be sent.")
    out: dict[str, Any] = {"msgtype": msgtype, "url": url}
    name = media.get("filename")
    if isinstance(name, str) and name.strip():
        out["filename"] = name.strip()[:255]
    info = media.get("info")
    if isinstance(info, dict):
        kept = {k: info[k] for k in ("mimetype", "size", "w", "h", "duration") if isinstance(info.get(k), (str, int)) and not isinstance(info.get(k), bool)}
        if kept:
            out["info"] = kept
    return out


def _reply_content(body: dict[str, Any]) -> dict[str, Any]:
    """The reply as the widget's composer made it: body and, optionally,
    formatted_body and one attached file, its caption the body (MSC2530).
    The relation and profile are the bridge's."""
    content = body.get("content")
    if not isinstance(content, dict):
        raise HTTPException(400, "content is required.")
    media = _reply_media(content.get("media"))
    text = content.get("body")
    if not isinstance(text, str) or len(text) > _MAX_BODY or not (text.strip() or media):
        raise HTTPException(400, "Write something first.")
    if media:
        out: dict[str, Any] = dict(media)
        out.setdefault("filename", "attachment")
        if not text.strip():
            # No caption: the body is the file's name.
            out["body"] = out["filename"]
            text = ""
        else:
            out["body"] = text
    else:
        out = {"msgtype": "m.text", "body": text}
    formatted = content.get("formatted_body")
    if text and isinstance(formatted, str) and formatted and len(formatted) <= _MAX_BODY * 4:
        out["format"] = "org.matrix.custom.html"
        out["formatted_body"] = formatted
    mentions = content.get("m.mentions")
    if isinstance(mentions, dict):
        users = mentions.get("user_ids")
        out["m.mentions"] = {"user_ids": [u for u in users if isinstance(u, str)][:50]} if isinstance(users, list) else {}
    else:
        out["m.mentions"] = {}
    return out


async def _profile_of(request: Request, user: str, account: Account) -> dict[str, Any]:
    """MSC4144 per-message profile for the user: their Profile Room's name
    and avatar, or their Matrix profile's."""
    synapse = request.app.state.synapse
    bot = bot_mxid(request.app.state.config)
    profile: dict[str, Any] = {"id": user}
    name = avatar = None
    if account.profile_room_id:
        try:
            name = ((await synapse.get_room_state(account.profile_room_id, "m.room.name", as_user_id=bot)) or {}).get("name")
            avatar = ((await synapse.get_room_state(account.profile_room_id, "m.room.avatar", as_user_id=bot)) or {}).get("url")
        except SynapseError:
            pass
    if not name or not avatar:
        try:
            matrix = await synapse.get_profile(user) or {}
        except SynapseError:
            matrix = {}
        name = name or matrix.get("displayname")
        avatar = avatar or matrix.get("avatar_url")
    if isinstance(name, str) and name:
        profile["displayname"] = name
    if isinstance(avatar, str) and avatar.startswith("mxc://"):
        profile["avatar_url"] = avatar
    return profile


@router.post("/widget/api/post/reply")
async def post_reply(request: Request) -> JSONResponse:
    user = _session_user(request)
    body = await _json(request)
    uri = _uri(body)
    content = _reply_content(body)
    account = await _acting(request, user)
    parent = await _post_in_matrix(request, user, uri, "reply")
    config = request.app.state.config
    bot = bot_mxid(config)
    synapse = request.app.state.synapse
    try:
        parent_event = await synapse.get_event(parent.room_id, parent.event_id, as_user_id=bot) or {}
    except SynapseError:
        parent_event = {}
    content["m.relates_to"] = {
        "rel_type": "m.thread",
        "event_id": _thread_root(parent_event, parent.event_id),
        "is_falling_back": False,
        "m.in_reply_to": {"event_id": parent.event_id},
    }
    if config.bridge.msc4144_per_message_profiles:
        content[PER_MESSAGE_PROFILE_FIELD] = await _profile_of(request, user, account)
    try:
        event_id = await synapse.send_message_event(parent.room_id, content, as_user_id=bot)
    except (SynapseError, httpx.HTTPError) as exc:
        raise HTTPException(502, "Couldn't post the reply in Matrix.") from exc
    # Published as the user's own: the bot only carried it into the room.
    event = {"type": "m.room.message", "sender": user, "room_id": parent.room_id, "event_id": event_id, "content": content}
    try:
        published = await publish_event_as_posts(request, account, event, reply_to=parent)
    except PdsError as exc:
        logger.warning("Widget reply %s by %s failed: %s", event_id, account.did, exc.message)
        published = None
    if published is None:
        raise HTTPException(502, "The reply is in Matrix, but it couldn't be published to Bluesky.")
    refresh_counts(request.app, uri)
    return JSONResponse({"room_id": parent.room_id, "event_id": event_id})
