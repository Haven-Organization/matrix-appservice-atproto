"""A Matrix room widget for the bridge: buttons for what ``]follow``,
``]block``, ``]replace room`` and the rest do as commands, as a small web
page any widget-capable client can show in a room. Modelled on
matrix-appservice-activitypub's.

Nothing the page's URL says is trusted (a client fills in
``$matrix_user_id``, but anyone can write a URL). The
page instead asks its client for a Matrix OpenID token, which the
homeserver itself vouches for (``SynapseClient.verify_openid_token``), and
gets a short-lived session for that user. Every ``/widget/api/*`` action
needs that session (``Authorization: Bearer <session>``). The page is the
same wherever it is opened; what is about a room asks the user to choose
one, which they have to be joined to.

Each action runs the same ``bridge.commands`` handler the command does --
same checks, and the same notice as its answer. The page only
shows state and triggers those; it holds no bridge logic of its own.
"""

from __future__ import annotations

import gzip
import logging
import secrets
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from bridge.admins import is_admin
from bridge.backstage_space import ACCOUNT_DATA_TYPE as BACKSTAGE_ACCOUNT_DATA_TYPE, ensure_backstage_space
from bridge.bridge_settings import (
    SettingError,
    apply_override,
    clear_override,
    definition_for,
    known_settings,
    refresh_effective_config,
    stored_overrides,
    value_of,
)
from bridge.atproto.handles import label_for_localpart
from bridge.commands import (
    _block_rkey,
    _handle_backfill,
    _handle_banner,
    _handle_block,
    _handle_chat,
    _handle_create_profile,
    _handle_follow,
    _handle_id,
    _handle_import_follows,
    import_needs_profile,
    may_import,
    _handle_unfollow,
    bot_mxid,
    notice,
    parse_follows_list,
    run_follows_import,
)
from bridge import grants
from bridge.follows import invite_to_room, run_in_background
from bridge.post_mirroring import import_post
from bridge.profile_sync import sync_profile_record
from bridge.spaces import add_room_to_space, replace_user_space
from bridge.synapse_client import SynapseError
from bridge.third_party import may_use_bridge
from bridge import widget_outsiders
from bridge.widget_answers import AnsweringRoute, asked_by, needs_room, room_in
from bridge.widget_limits import limit
from bridge.widget_ui import API_MIN, API_VERSION, Page, add_bundle_routes, build_page, font_response

logger = logging.getLogger(__name__)

# Reading is for anyone who may open the widget.
_OPEN_TO_ALL = ("/widget/api/session", "/widget/api/browse/", "/widget/api/known/")


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[len("bearer "):].strip() if auth.lower().startswith("bearer ") else ""


async def require_local_user(request: Request) -> None:
    """Every action here is one a command does, so it is for whom the
    commands are (``bridge.commands``): this homeserver's users, and those
    of other homeservers with a grant (``bridge.third_party``). Checked for
    all of them in one place, as the handlers they share don't check.
    Deleting an identity is always up to its owner, grant or not."""
    path = request.url.path
    if request.method in ("GET", "HEAD", "OPTIONS") or path.startswith(_OPEN_TO_ALL):
        return
    entry = _sessions.get(_bearer(request))
    # Without a session, refused by the route itself.
    if entry is None or path == "/widget/api/delete_profile" or await may_use_bridge(request.app, entry[0]):
        return
    raise HTTPException(403, f"This is only for users of {request.app.state.config.synapse.server_name}.")


# About the room they name, which the user chose.
_ROOM_ACTIONS = frozenset(f"/widget/api/{name}" for name in (
    "replace_room", "backfill", "link_profile", "unlink_profile", "delete_profile",
))


async def require_room(request: Request) -> None:
    await needs_room(request, _ROOM_ACTIONS)


router = APIRouter(dependencies=[Depends(require_local_user), Depends(require_room)], route_class=AnsweringRoute)

_HLS_VERSION = "1.7.4"
_DIRECT_FILE = Path(__file__).parent / "widget_direct.js"
_HLS_FILE = Path(__file__).parent / "widget_vendor" / f"hls-{_HLS_VERSION}.min.js"

# -- sessions -----------------------------------------------------------------
#
# In memory only: after a restart an open widget just signs in again on its
# next action, which the page does without the user noticing, and a leaked
# session is useless once the process it was made by is gone.
_SESSION_TTL_SECONDS = 3600
_sessions: dict[str, tuple[str, float]] = {}  # session -> (matrix_user_id, expires_at)


# Sessions of outsiders: users of other homeservers.
_outsiders: set[str] = set()


def _new_session(matrix_user_id: str, *, outsider: bool = False) -> str:
    now = time.monotonic()
    for session_id, (_user, expires_at) in list(_sessions.items()):
        if expires_at < now:
            del _sessions[session_id]
    _outsiders.intersection_update(_sessions)
    if outsider and len(_outsiders) >= widget_outsiders.MAX_SESSIONS:
        raise HTTPException(429, "Too many users of other homeservers are signed in right now. Try again later.")
    session_id = secrets.token_urlsafe(32)
    if outsider:
        _outsiders.add(session_id)
    _sessions[session_id] = (matrix_user_id, now + _SESSION_TTL_SECONDS)
    return session_id


def _session_user(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise HTTPException(401, "Missing session -- reload the widget.")
    session_id = auth[len("bearer "):].strip()
    entry = _sessions.get(session_id)
    if entry is None or time.monotonic() > entry[1]:
        _sessions.pop(session_id, None)
        raise HTTPException(401, "Session expired -- reload the widget.")
    if session_id in _outsiders:
        widget_outsiders.check(request, entry[0])
    limit(request, entry[0])
    asked_by(entry[0])
    return entry[0]


async def _room_member(request: Request, room_id: str) -> str:
    """The session's user, provided they are joined to ``room_id``, a room
    they chose, if there is one."""
    user = _session_user(request)
    if not room_id:
        return user
    if room_in(room_id) != room_id:
        raise HTTPException(400, "That isn't a room.")
    bot = bot_mxid(request.app.state.config)
    try:
        member = await request.app.state.synapse.get_room_state(
            room_id, "m.room.member", user, as_user_id=bot
        )
    except SynapseError:
        member = None
    if (member or {}).get("membership") != "join":
        raise HTTPException(403, f"You and {bot} both need to be in that room.")
    return user


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("room_id", ""), str):
        raise HTTPException(400, "That isn't a request.")
    return body


def _handle_argument(body: dict[str, Any]) -> str:
    handle = body.get("handle")
    return handle.strip() if isinstance(handle, str) else ""


# -- sign-in --------------------------------------------------------------------


@router.post("/widget/api/session")
async def widget_session(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        body = {}
    access_token = body.get("access_token") if isinstance(body, dict) else None
    server_name = body.get("matrix_server_name") if isinstance(body, dict) else None
    if not isinstance(access_token, str) or not access_token or not isinstance(server_name, str):
        raise HTTPException(400, "access_token and matrix_server_name are required")
    config = request.app.state.config
    outsider = server_name != config.synapse.server_name
    if not outsider:
        user = await request.app.state.synapse.verify_openid_token(access_token)
        if user is None or user.split(":", 1)[-1] != config.synapse.server_name:
            raise HTTPException(403, "Could not verify who you are with the homeserver.")
    elif config.bridge.widget_other_homeservers:
        user = await widget_outsiders.verify(request, server_name, access_token)
        # Someone with a grant is a user of the bridge like a local one.
        outsider = not await may_use_bridge(request.app, user)
    else:
        raise HTTPException(403, f"This widget only works for accounts on {config.synapse.server_name}.")
    return JSONResponse({
        "session_id": _new_session(user, outsider=outsider), "matrix_user_id": user, "outsider": outsider,
        "api": API_VERSION, "api_min": API_MIN,
    })


# -- what the page shows ----------------------------------------------------------


async def _display_name(request: Request, user_id: str) -> str | None:
    try:
        return (await request.app.state.synapse.get_profile(user_id)).get("displayname")
    except SynapseError:
        return None


async def _default_profile(request: Request, user: str, own: Any) -> dict[str, Any]:
    """What "create profile" would give the user, and whether they may
    (``access``: "eligible" or "none"; ``problem``: why it would be refused)."""
    app = request.app
    localpart, _, server = user.removeprefix("@").partition(":")
    local = await may_use_bridge(app, user)
    problem = None
    if own is not None:
        handle = app.state.pds.handle_of(own)
    elif local:
        # As claim_handle_for_user decides, short of reaching the hostname.
        policy = app.state.handle_policy
        label = policy.default_label(user)
        claim = await app.state.repository.get_handle_claim(label)
        if claim is None or claim.matrix_user_id != user:
            rejection = policy.namespace_problem(user, label) or policy.check(label)
            if rejection is not None:
                problem = rejection.message
            elif claim is not None:
                problem = f"'{policy.handle_for_label(label)}' is already another user's handle."
        handle = policy.handle_for_label(label)
    else:
        handle = f"{label_for_localpart(localpart)}.{server}"
    return {
        "access": "eligible" if local else "none", "handle": f"@{handle}", "problem": problem, "custom": False,
        "display_name": (await _display_name(request, user) if local else None) or localpart,
    }


@router.get("/widget/api/context")
async def widget_context(request: Request) -> JSONResponse:
    user = _session_user(request)
    app = request.app
    config = app.state.config
    repository = app.state.repository
    own = await repository.get_account_for_user(user)
    policy = app.state.handle_policy

    return JSONResponse(
        {
            "matrix_user_id": user,
            "is_admin": _bearer(request) not in _outsiders and await is_admin(app, user),
            "has_profile": own is not None,
            "has_profile_room": own is not None and bool(own.profile_room_id),
            "can_import": await may_import(app, user),
            "profile": await _default_profile(request, user, own),
            # The active identity's: what acts for them outside their
            # Profile Rooms. Every identity is in "identities".
            "own_handle": app.state.pds.handle_of(own) if own is not None else None,
            "identities": await _identities(app, user),
            # How many identities they may have (admins any number), and
            # what a new one named "name" would be called.
            "max_identities": config.bridge.max_identities_per_user,
            "handle_example": policy.handle_for_label(policy.requested_label(user, "name") or policy.default_label(user)),
            "domain": policy.user_domain(user),
            "backfill_default_count": config.atproto.follow_backfill_count,
            "command_prefix": config.appservice.command_prefix,
        },
        headers={"Cache-Control": "no-store"},
    )


async def _identities(app: Any, user: str) -> list[dict[str, Any]]:
    """The user's identities, numbered as ``]id`` numbers them."""
    active = await app.state.repository.get_account_for_user(user)
    return [
        {
            "number": number, "handle": app.state.pds.handle_of(account), "did": account.did,
            "active": active is not None and account.did == active.did,
            "has_profile_room": bool(account.profile_room_id), "profile_room": account.profile_room_id or None,
        }
        for number, account in enumerate(await app.state.repository.list_accounts_for_user(user), start=1)
    ]


@router.get("/widget/api/identities")
async def widget_identities(request: Request) -> JSONResponse:
    """Every Bluesky identity the user has, and which is active: what
    ``]id list`` says. The same list is in the context."""
    user = _session_user(request)
    return JSONResponse({"identities": await _identities(request.app, user)}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/identities/switch")
async def widget_identities_switch(request: Request) -> JSONResponse:
    """Make one of the user's identities the active one, as ``]id <n|handle>``."""
    body = await _json(request)
    identity = str(body.get("identity") or "").strip()
    if not identity or " " in identity or identity.lower() == "list":
        raise HTTPException(400, "Which identity? Give its number or handle.")
    return await _dispatch(request, "", _handle_id, argument=identity)


async def _room_details(request: Request, user: str, room_id: str) -> dict[str, Any]:
    """What a room is to the bridge, for the actions there are for it."""
    app = request.app
    config = app.state.config
    repository = app.state.repository
    own = await repository.get_account_for_user(user)

    room: dict[str, Any] = {"kind": "unmanaged"}
    profile_account = await repository.get_account_for_profile_room(room_id)
    remote = await repository.get_remote_account_for_room(room_id)
    chat = await repository.get_chat_room_for_room(room_id)
    if profile_account is not None:
        handle = app.state.pds.handle_of(profile_account)
        try:
            name = ((await app.state.synapse.get_room_state(room_id, "m.room.name", as_user_id=bot_mxid(config))) or {}).get("name")
        except SynapseError:
            name = None
        room = {
            "kind": "profile",
            "is_owner": profile_account.matrix_user_id == user,
            "handle": handle,
            "did": profile_account.did,
            "display_name": name,
            "public_url": f"https://bsky.app/profile/{handle}",
        }
    elif remote is not None:
        room = {
            "kind": "remote",
            "handle": remote.handle,
            "did": remote.did,
            "display_name": await _display_name(request, remote.ghost_user_id),
            "public_url": f"https://bsky.app/profile/{remote.handle}",
            "is_following": own is not None and await repository.get_follow_rkey(own.did, remote.did) is not None,
            "is_blocked": own is not None and await _block_rkey(request, own, remote.did) is not None,
        }
    elif chat is not None:
        other = await repository.get_remote_account(chat.remote_did)
        room = {
            "kind": "chat",
            "is_owner": own is not None and chat.local_did == own.did,
            "handle": other.handle if other else None,
            "did": chat.remote_did,
        }
    elif (owner := await repository.get_notifications_room_owner(room_id)) is not None:
        room = {"kind": "notifications", "is_owner": owner == user}
    elif (owner := await repository.get_space_owner(room_id)) is not None:
        room = {"kind": "space", "is_owner": owner == user}
    return room


@router.get("/widget/api/rooms")
async def widget_rooms(request: Request) -> JSONResponse:
    """The bridged rooms the user can choose from, for what is about one.
    Whether they are in it is checked once it is chosen."""
    user = _session_user(request)
    repository = request.app.state.repository
    own = await repository.get_account_for_user(user)
    rooms: list[dict[str, str]] = []
    if own is not None and own.profile_room_id:
        rooms.append({"room_id": own.profile_room_id, "name": f"@{request.app.state.pds.handle_of(own)}", "kind": "Your profile"})
    notifications = await repository.get_notifications_room(user)
    if notifications:
        rooms.append({"room_id": notifications, "name": "Notifications", "kind": "Notifications"})
    if own is not None:
        for chat in await repository.list_chat_rooms(own.did):
            other = await repository.get_remote_account(chat.remote_did)
            rooms.append({"room_id": chat.room_id, "name": f"@{other.handle}" if other else chat.remote_did, "kind": "Chat"})
        for remote in await repository.list_follows(own.did):
            rooms.append({"room_id": remote.room_id, "name": f"@{remote.handle}", "kind": "Account you follow"})
    return JSONResponse({"rooms": rooms}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/room")
async def widget_room(request: Request, room: str) -> JSONResponse:
    """A room the user chose, by its ID, address or a link to it."""
    _session_user(request)
    app = request.app
    room_id = room_in(room)
    if room_id is None:
        raise HTTPException(400, "That isn't a room's ID, address or link.")
    if room_id.startswith("#"):
        try:
            room_id = await app.state.synapse.resolve_room_alias(room_id)
        except SynapseError as exc:
            raise HTTPException(404, "There is no room with that address.") from exc
    user = await _room_member(request, room_id)
    try:
        named = await app.state.synapse.get_room_state(room_id, "m.room.name", as_user_id=bot_mxid(app.state.config))
    except SynapseError:
        named = None
    details = await _room_details(request, user, room_id)
    return JSONResponse(
        {**details, "room_id": room_id, "name": str((named or {}).get("name") or "") or details.get("display_name") or room_id},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/widget/api/following")
async def widget_following(request: Request) -> JSONResponse:
    user = _session_user(request)
    repository = request.app.state.repository
    own = await repository.get_account_for_user(user)
    follows = await repository.list_follows(own.did) if own is not None else []
    entries = [{"did": remote.did, "handle": remote.handle, "room_id": remote.room_id} for remote in follows]
    return JSONResponse({"following": entries}, headers={"Cache-Control": "no-store"})


# -- actions ----------------------------------------------------------------------
#
# Each answers {"ok": true} whatever the handler decided: the page reloads
# its context afterwards, and shows what the bot would have said
# (bridge.widget_answers).


async def _dispatch(request: Request, room_id: str, handler, /, **kwargs: Any) -> JSONResponse:
    user = await _room_member(request, room_id)
    try:
        await handler(request, sender=user, room_id=room_id, **kwargs)
    except SynapseError as exc:
        logger.warning("Widget action in %s failed: %s", room_id, exc, exc_info=True)
        raise HTTPException(502, "The homeserver refused that -- try again.") from exc
    return JSONResponse({"ok": True})


@router.post("/widget/api/follow")
async def widget_follow(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, "", _handle_follow, argument=_handle_argument(body))


@router.post("/widget/api/unfollow")
async def widget_unfollow(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, "", _handle_unfollow, argument=_handle_argument(body))


@router.post("/widget/api/block")
async def widget_block(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, "", _handle_block, argument=_handle_argument(body), block=True)


@router.post("/widget/api/unblock")
async def widget_unblock(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, "", _handle_block, argument=_handle_argument(body), block=False)


@router.post("/widget/api/chat")
async def widget_chat(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, "", _handle_chat, argument=_handle_argument(body))


@router.post("/widget/api/import")
async def widget_import(request: Request) -> JSONResponse:
    """Bring one post into Matrix (a bsky.app link or at:// URI), invite the
    user to its room, and say where it is, so the page can link to it."""
    # Imported here: bridge.widget_browse builds on this module.
    from bridge.widget_browse import resolve_post_reference

    body = await _json(request)
    user = _session_user(request)
    if not await may_import(request.app, user):
        raise HTTPException(403, import_needs_profile(request.app.state.config))
    url = body.get("url")
    if not isinstance(url, str) or not url.strip():
        raise HTTPException(400, "url is required")
    uri = await resolve_post_reference(request, url)
    if uri is None:
        raise HTTPException(400, "That isn't a Bluesky post link.")
    app = request.app
    found = await import_post(app, uri)
    if found is None:
        raise HTTPException(400, "Couldn't import that post.")
    if await app.state.repository.get_account(uri.split("/")[2]) is None:
        # A remote account's room: shared, so invite the user in. A local
        # user's Profile Room is theirs to let people into.
        await invite_to_room(app, found.room_id, user)
        await add_room_to_space(app, user, found.room_id)
    return JSONResponse({"ok": True, "room_id": found.room_id, "event_id": found.event_id})


@router.post("/widget/api/import_follows_from")
async def widget_import_follows_from(request: Request) -> JSONResponse:
    body = await _json(request)
    if not _handle_argument(body):
        raise HTTPException(400, "handle is required")
    return await _dispatch(request, "", _handle_import_follows, argument=_handle_argument(body), content={})


@router.post("/widget/api/import_follows")
async def widget_import_follows(request: Request) -> JSONResponse:
    """Like replying ``import follows`` to an uploaded file, but the page
    hands over the file itself."""
    user = _session_user(request)
    own = await request.app.state.repository.get_account_for_user(user)
    if own is None:
        raise HTTPException(400, "You need a Bluesky identity before importing follows.")
    references = parse_follows_list((await request.body()).decode("utf-8", errors="replace"))
    if not references:
        raise HTTPException(
            400, "That file doesn't list any Bluesky accounts -- expected one handle, DID or bsky.app profile link per line."
        )
    await notice(
        request, "",
        f"Importing {len(references)} follows -- this can take a while (each new account gets its own room). "
        "I'll post a summary in your Notifications Room when it's done.",
    )
    run_in_background(request.app, run_follows_import(request, account=own, room_id="", references=references))
    return JSONResponse({"ok": True, "count": len(references)})


@router.post("/widget/api/backfill")
async def widget_backfill(request: Request) -> JSONResponse:
    body = await _json(request)
    count = body.get("count")
    argument = str(int(count)) if isinstance(count, (int, float)) and count else ""
    return await _dispatch(request, body["room_id"], _handle_backfill, argument=argument, content={})


@router.post("/widget/api/create_profile")
async def widget_create_profile(request: Request) -> JSONResponse:
    """``]create profile``, or with ``custom_id`` (a handle) ``]create
    profile <handle>``: one more identity. ``created`` says whether there
    is a new one; if not, the bot's answer says why."""
    body = await _json(request)
    custom_id = body.get("custom_id") or ""
    if not isinstance(custom_id, str) or len(custom_id.split()) > 1:
        raise HTTPException(400, "A handle has no spaces.")
    user = _session_user(request)
    repository = request.app.state.repository
    before = len(await repository.list_accounts_for_user(user))
    await _dispatch(request, "", _handle_create_profile, argument=custom_id.strip())
    created = len(await repository.list_accounts_for_user(user)) > before
    return JSONResponse({"ok": True, "created": created})


async def _danger(request: Request, action: str) -> JSONResponse:
    """The Danger Zone commands. The page has already asked "are you
    sure?", so these run straight away, as in matrix-appservice-activitypub
    -- except deleting a profile, which can never be undone (its DID is
    retired for good): that posts the usual warning in the room, to be
    confirmed there by replying "confirm"."""
    # Imported here: bridge.danger builds on bridge.commands, as this does.
    from bridge import danger

    body = await _json(request)
    if action == "delete_profile":
        return await _dispatch(request, body["room_id"], danger.handle_delete_profile)
    executor = danger._EXECUTORS[action]
    return await _dispatch(request, body["room_id"], executor, args={})


@router.post("/widget/api/link_profile")
async def widget_link_profile(request: Request) -> JSONResponse:
    return await _danger(request, "link_profile")


@router.post("/widget/api/unlink_profile")
async def widget_unlink_profile(request: Request) -> JSONResponse:
    return await _danger(request, "unlink_profile")


@router.post("/widget/api/replace_room")
async def widget_replace_room(request: Request) -> JSONResponse:
    return await _danger(request, "replace_room")


@router.post("/widget/api/delete_profile")
async def widget_delete_profile(request: Request) -> JSONResponse:
    return await _danger(request, "delete_profile")


@router.post("/widget/api/upload_banner")
async def widget_upload_banner(request: Request, room_id: str) -> JSONResponse:
    """``banner``, given the image itself: uploaded as the bot (the
    appservice can't upload as a real user), which doesn't matter to the
    banner -- only that the media exists."""
    user = await _room_member(request, room_id)
    data = await request.body()
    if not data:
        raise HTTPException(400, "No image received")
    content_type = request.headers.get("content-type") or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(400, "That isn't an image")
    try:
        mxc = await request.app.state.synapse.upload_media(
            data, content_type, "banner", as_user_id=bot_mxid(request.app.state.config)
        )
        await _handle_banner(request, sender=user, room_id=room_id, argument=mxc, content={})
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that image.") from exc
    return JSONResponse({"ok": True})


# -- own profile ----------------------------------------------------------------------


async def _own_profile_room(request: Request) -> tuple[str, Any]:
    user = _session_user(request)
    own = await request.app.state.repository.get_account_for_user(user)
    if own is None or not own.profile_room_id:
        raise HTTPException(400, "You need a Bluesky identity with a Profile Room first.")
    return user, own


async def _sync_profile(request: Request, own: Any) -> None:
    try:
        await sync_profile_record(request.app, own)
    except Exception:
        logger.exception("Profile sync for %s failed", own.did)
        raise HTTPException(502, "Saved in your Profile Room, but publishing it to Bluesky failed. Try again shortly.")


@router.get("/widget/api/general_settings")
async def widget_general_settings(request: Request) -> JSONResponse:
    """The Settings > General tab's preferences, as the Notifications tab's."""
    from bridge.user_settings import GENERAL_KEYS

    return await _preferences(request, GENERAL_KEYS)


@router.post("/widget/api/general_settings")
async def widget_set_general_setting(request: Request) -> JSONResponse:
    from bridge.user_settings import GENERAL_KEYS

    return await _set_preference(request, GENERAL_KEYS)


@router.get("/widget/api/notification_settings")
async def widget_notification_settings(request: Request) -> JSONResponse:
    """The Settings > Notifications tab: each notification preference
    (``bridge.user_settings``) with its label, description and value."""
    from bridge.user_settings import NOTIFICATION_KEYS

    return await _preferences(request, NOTIFICATION_KEYS)


async def _preferences(request: Request, keys: tuple[str, ...]) -> JSONResponse:
    from bridge.user_settings import SETTINGS, get_setting

    user = _session_user(request)
    repository = request.app.state.repository
    settings = [
        {
            "key": key, "label": SETTINGS[key].label, "description": SETTINGS[key].description,
            "value": await get_setting(repository, user, key),
        }
        for key in keys
    ]
    return JSONResponse({"settings": settings, "has_identity": True}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/notification_settings")
async def widget_set_notification_setting(request: Request) -> JSONResponse:
    """Turn one notification preference on or off (``{"key", "value"}``),
    as ``set`` does."""
    from bridge.user_settings import NOTIFICATION_KEYS

    return await _set_preference(request, NOTIFICATION_KEYS)


async def _set_preference(request: Request, keys: tuple[str, ...]) -> JSONResponse:
    from bridge.user_settings import set_setting

    user = _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Expected a JSON body")
    key = body.get("key") if isinstance(body, dict) else None
    if key not in keys:
        raise HTTPException(400, "Unknown setting")
    message = await set_setting(request.app.state.repository, user, key, "on" if body.get("value") else "off")
    return JSONResponse({"ok": True, "message": message})


@router.post("/widget/api/profile")
async def widget_edit_profile(request: Request) -> JSONResponse:
    """Change the display name and bio: the Profile Room's name and topic,
    which the profile record is then synced from."""
    _user, own = await _own_profile_room(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, "Expected a JSON object")
    config = request.app.state.config
    synapse = request.app.state.synapse
    changes = []
    if isinstance(body.get("display_name"), str):
        name = body["display_name"].strip()
        if len(name) > 64:
            raise HTTPException(400, "A display name can be at most 64 characters.")
        changes.append(("m.room.name", {"name": name}))
    if isinstance(body.get("bio"), str):
        bio = body["bio"].strip()
        if len(bio) > 256:
            raise HTTPException(400, "A bio can be at most 256 characters.")
        changes.append(("m.room.topic", {"topic": bio}))
    if not changes:
        raise HTTPException(400, "Nothing to change")
    try:
        for state_type, content in changes:
            await synapse.send_state_event(own.profile_room_id, state_type, content, as_user_id=bot_mxid(config))
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that change to your Profile Room.") from exc
    await _sync_profile(request, own)
    return JSONResponse({"ok": True})


@router.post("/widget/api/upload_avatar")
async def widget_upload_avatar(request: Request) -> JSONResponse:
    """Set the Profile Room's avatar (the profile's avatar) from an image
    the page uploads. Stored as the bot: the appservice can't upload as a
    real user."""
    _user, own = await _own_profile_room(request)
    data = await request.body()
    if not data:
        raise HTTPException(400, "No image received")
    content_type = request.headers.get("content-type") or "application/octet-stream"
    if not content_type.startswith("image/"):
        raise HTTPException(400, "That isn't an image")
    synapse = request.app.state.synapse
    bot = bot_mxid(request.app.state.config)
    try:
        mxc = await synapse.upload_media(data, content_type, "avatar", as_user_id=bot)
        await synapse.send_state_event(own.profile_room_id, "m.room.avatar", {"url": mxc}, as_user_id=bot)
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that image.") from exc
    await _sync_profile(request, own)
    return JSONResponse({"ok": True})


# -- room recovery --------------------------------------------------------------------

_RECOVERY_ROOM_KINDS = ("profile", "notifications", "space")


async def _recovery_room_id(request: Request, user: str, kind: str) -> str | None:
    """The room one Room recovery row stands for, always looked up here,
    never taken from the page."""
    repository = request.app.state.repository
    if kind == "profile":
        own = await repository.get_account_for_user(user)
        return own.profile_room_id if own is not None and own.profile_room_id else None
    if kind == "notifications":
        return await repository.get_notifications_room(user)
    if kind == "space":
        return await repository.get_user_space(user)
    raise HTTPException(400, "Unknown room kind")


@router.get("/widget/api/recovery_rooms")
async def widget_recovery_rooms(request: Request) -> JSONResponse:
    """Whether the user is in their Profile Room, notifications room and
    space, checked live, for the Settings page's Room recovery card."""
    user = _session_user(request)
    synapse = request.app.state.synapse
    bot = bot_mxid(request.app.state.config)
    result: dict[str, dict[str, Any]] = {}
    for kind in _RECOVERY_ROOM_KINDS:
        room_id = await _recovery_room_id(request, user, kind)
        if room_id is None:
            result[kind] = {"room_id": None, "status": "not_created"}
            continue
        try:
            members = await synapse.get_joined_members(room_id, as_user_id=bot)
        except SynapseError:
            members = []
        result[kind] = {"room_id": room_id, "status": "open" if user in members else "rejoin"}
    own = await request.app.state.repository.get_account_for_user(user)
    if own is not None:
        result["profile"]["identity"] = "@" + request.app.state.pds.handle_of(own)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/rejoin_room")
async def widget_rejoin_room(request: Request) -> JSONResponse:
    """Invite the user (only ever the user) back into one of those rooms."""
    user = _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    kind = body.get("kind", "") if isinstance(body, dict) else ""
    room_id = await _recovery_room_id(request, user, kind)
    if room_id is None:
        raise HTTPException(404, "That room hasn't been created yet")
    try:
        await request.app.state.synapse.invite_user(room_id, user, as_user_id=bot_mxid(request.app.state.config))
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that invite, try again.") from exc
    return JSONResponse({"ok": True})


async def _replace_space(request: Request, user: str) -> JSONResponse:
    try:
        new_space = await replace_user_space(request.app, user)
    except LookupError as exc:
        raise HTTPException(404, "There is no space to replace yet.") from exc
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that, try again.") from exc
    return JSONResponse({"ok": True, "room_id": new_space})


@router.post("/widget/api/replace_space")
async def widget_replace_space(request: Request) -> JSONResponse:
    """Replace the user's own space. The page asks first: a space has no
    timeline for the bot to ask in."""
    return await _replace_space(request, _session_user(request))


# -- admin --------------------------------------------------------------------------------
#
# Every route re-checks that the session's user is a bridge admin.


async def _admin(request: Request) -> str:
    user = _session_user(request)
    if not await is_admin(request.app, user):
        raise HTTPException(403, "Only a bridge admin can do this.")
    return user


@router.get("/widget/api/admin/grants")
async def widget_admin_grants(request: Request) -> JSONResponse:
    """Every third-party access grant and ban, as ``]allowed`` lists them."""
    await _admin(request)
    grants = await request.app.state.repository.list_third_party_allows()
    return JSONResponse(
        {
            "third_party_access": request.app.state.config.bridge.third_party_access,
            # What a grant's "domain" may be, the primary one first.
            "domains": request.app.state.handle_policy.domains,
            "grants": [
                {
                    "rule_type": g.rule_type, "value": g.value, "tier": g.tier,
                    "granted_by": g.granted_by, "granted_at": g.granted_at, "domain": g.domain,
                }
                for g in grants
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


def _grant_argument(request: Request, body: dict[str, Any], *, with_domain: bool) -> str:
    """What follows ``]allow``/``]disallow`` for this request."""
    rule_type, value = body.get("rule_type"), body.get("value")
    if rule_type not in grants.RULE_TYPES or not isinstance(value, str) or not value.strip() or len(value.split()) > 1:
        raise HTTPException(400, f"rule_type must be one of {', '.join(grants.RULE_TYPES)}, and a value is required.")
    argument = f"{rule_type} {value.strip()}"
    domain = body.get("domain")
    if with_domain and isinstance(domain, str) and domain.strip():
        domain = domain.strip().lower().rstrip(".")
        domains = request.app.state.handle_policy.domains
        if domain not in domains:
            raise HTTPException(400, f"{domain} isn't one of this bridge's domains ({', '.join(domains)}).")
        argument += f" domain {domain}"
    return argument


@router.post("/widget/api/admin/allow")
async def widget_admin_allow(request: Request) -> JSONResponse:
    """As ``]allow``: a user at once, a homeserver once the admin replies
    "confirm" to the warning in their notifications room."""
    await _admin(request)
    body = await _json(request)
    return await _dispatch(request, "", grants.handle_allow, argument=_grant_argument(request, body, with_domain=True))


@router.post("/widget/api/admin/disallow")
async def widget_admin_disallow(request: Request) -> JSONResponse:
    """As ``]disallow``: bans a user, or takes a homeserver's grant away."""
    await _admin(request)
    body = await _json(request)
    return await _dispatch(request, "", grants.handle_disallow, argument=_grant_argument(request, body, with_domain=False))


@router.get("/widget/api/admin/identities")
async def widget_admin_identities(request: Request) -> JSONResponse:
    """Every local Bluesky account. Never includes signing keys."""
    await _admin(request)
    pds = request.app.state.pds
    identities = [
        {
            "did": account.did,
            "handle": pds.handle_of(account),
            "owner_matrix_id": account.matrix_user_id,
            "room_id": account.profile_room_id or None,
            "registered": account.plc_registered,
            "active": account.active,
            "created_at": account.created_at,
        }
        for account in await request.app.state.repository.list_accounts()
    ]
    return JSONResponse({"identities": identities}, headers={"Cache-Control": "no-store"})


@router.get("/widget/api/admin/rooms")
async def widget_admin_rooms(request: Request) -> JSONResponse:
    """Every Matrix room the bridge manages, and what it stands for."""
    await _admin(request)
    repository = request.app.state.repository
    pds = request.app.state.pds
    rooms: list[dict[str, Any]] = []
    for account in await repository.list_accounts():
        user = account.matrix_user_id
        handle = pds.handle_of(account)
        if account.profile_room_id:
            rooms.append({"room_id": account.profile_room_id, "kind": "Profile", "maps_to": handle, "owner_matrix_id": user})
        space = await repository.get_user_space(user)
        if space:
            rooms.append({"room_id": space, "kind": "Space", "maps_to": handle, "owner_matrix_id": user})
        notifications = await repository.get_notifications_room(user)
        if notifications:
            rooms.append({"room_id": notifications, "kind": "Notifications", "maps_to": handle, "owner_matrix_id": user})
        for chat in await repository.list_chat_rooms(account.did):
            other = await repository.get_remote_account(chat.remote_did)
            rooms.append({
                "room_id": chat.room_id, "kind": "Chat", "maps_to": other.handle if other else chat.remote_did,
                "owner_matrix_id": user,
            })
    for remote in await repository.list_remote_accounts():
        rooms.append({"room_id": remote.room_id, "kind": "Remote User", "maps_to": remote.handle, "owner_matrix_id": None})
    return JSONResponse({"rooms": rooms}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/admin/room_invite")
async def widget_admin_room_invite(request: Request) -> JSONResponse:
    """Invite the calling admin into one of the bridge's rooms (``room``,
    not ``room_id``: they aren't in it yet), so they can act on it there."""
    user = await _admin(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    room_id = room_in(str(body.get("room") or "")) if isinstance(body, dict) else None
    if room_id is None or not room_id.startswith("!"):
        raise HTTPException(400, "That isn't a room ID.")
    try:
        await request.app.state.synapse.invite_user(room_id, user, as_user_id=bot_mxid(request.app.state.config))
    except SynapseError as exc:
        if exc.errcode == "M_FORBIDDEN" and "already in the room" in str(exc).lower():
            raise HTTPException(409, "You're already in that room.") from exc
        raise HTTPException(502, "The homeserver refused that invite, try again.") from exc
    return JSONResponse({"ok": True})


@router.post("/widget/api/admin/replace_space")
async def widget_admin_replace_space(request: Request) -> JSONResponse:
    """Replace someone's space, for an admin."""
    await _admin(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    user = body.get("user") if isinstance(body, dict) else None
    if not isinstance(user, str) or not user.startswith("@"):
        raise HTTPException(400, "Whose space?")
    return await _replace_space(request, user)


async def _stored_backstage_space(request: Request) -> str | None:
    cached = getattr(request.app.state, "backstage_space_id", None)
    if cached:
        return cached
    try:
        stored = await request.app.state.synapse.get_account_data(
            bot_mxid(request.app.state.config), BACKSTAGE_ACCOUNT_DATA_TYPE
        )
    except SynapseError:
        return None
    return (stored or {}).get("room_id") or None


@router.get("/widget/api/admin/backstage_space")
async def widget_admin_backstage_space(request: Request) -> JSONResponse:
    """The backstage space (see ``bridge.backstage_space``): whether it is
    on, and its room ID (created here if it is on and doesn't exist yet)."""
    await _admin(request)
    enabled = request.app.state.config.bridge.backstage_space_enabled
    room_id = await ensure_backstage_space(request.app) if enabled else await _stored_backstage_space(request)
    return JSONResponse({"enabled": enabled, "room_id": room_id}, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/admin/backstage_space/invite")
async def widget_admin_backstage_space_invite(request: Request) -> JSONResponse:
    """Invite the calling admin into the backstage space, only when asked:
    membership lets them join every room that trusts the space."""
    user = await _admin(request)
    if request.app.state.config.bridge.backstage_space_enabled:
        room_id = await ensure_backstage_space(request.app)
    else:
        room_id = await _stored_backstage_space(request)
    if room_id is None:
        raise HTTPException(409, "The backstage space doesn't exist yet, turn on bridge.backstage_space_enabled first.")
    try:
        await request.app.state.synapse.invite_user(room_id, user, as_user_id=bot_mxid(request.app.state.config))
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that invite, try again.") from exc
    return JSONResponse({"ok": True, "room_id": room_id})


_OVERRIDES_DISABLED = (
    "Changing settings here is turned off. Set bridge.allow_db_setting_overrides: true in config.yaml to turn it on."
)


@router.get("/widget/api/admin/settings")
async def widget_admin_settings(request: Request) -> JSONResponse:
    """Every registered setting (see ``bridge.bridge_settings``), editable
    or not. A sensitive setting's value is never sent."""
    await _admin(request)
    base_config = request.app.state.base_config
    config = request.app.state.config
    overrides_enabled = base_config.bridge.allow_db_setting_overrides
    stored = await stored_overrides(request.app.state.repository) if overrides_enabled else {}
    settings = [
        {
            "key": definition.key,
            "section": definition.section,
            "label": definition.label,
            "description": definition.description,
            "type": definition.value_type,
            "enum_choices": list(definition.enum_choices) if definition.enum_choices else None,
            # Read-only across the board while the switch is off.
            "editable": definition.editable and overrides_enabled,
            "sensitive": definition.sensitive,
            "source": "database" if definition.editable and definition.key in stored else "config",
            "value": None if definition.sensitive else _json_value(value_of(config, definition)),
        }
        for definition in known_settings()
    ]
    return JSONResponse(
        {"overrides_enabled": overrides_enabled, "settings": settings}, headers={"Cache-Control": "no-store"}
    )


def _json_value(value: Any) -> Any:
    return list(value) if isinstance(value, tuple) else value


@router.post("/widget/api/admin/settings/{key}")
async def widget_admin_set_setting(request: Request, key: str) -> JSONResponse:
    """Store one setting and apply it. The switch is checked before the
    key, so every key is refused alike while it is off."""
    user = await _admin(request)
    if not request.app.state.base_config.bridge.allow_db_setting_overrides:
        raise HTTPException(400, _OVERRIDES_DISABLED)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or "value" not in body:
        raise HTTPException(400, "value is required")
    try:
        value = await apply_override(
            request.app.state.repository, key, body["value"], current_config=request.app.state.config
        )
    except SettingError as exc:
        raise HTTPException(400, str(exc)) from exc
    await refresh_effective_config(request.app)
    logger.info("Setting %s changed by %s", key, user)
    return JSONResponse({"key": key, "value": _json_value(value), "source": "database"})


@router.post("/widget/api/admin/settings/{key}/reset")
async def widget_admin_reset_setting(request: Request, key: str) -> JSONResponse:
    """Drop one stored setting, back to what config.yaml says."""
    user = await _admin(request)
    if not request.app.state.base_config.bridge.allow_db_setting_overrides:
        raise HTTPException(400, _OVERRIDES_DISABLED)
    try:
        await clear_override(request.app.state.repository, key)
    except SettingError as exc:
        raise HTTPException(400, str(exc)) from exc
    await refresh_effective_config(request.app)
    logger.info("Setting %s reset to config.yaml by %s", key, user)
    definition = definition_for(key)
    return JSONResponse(
        {"key": key, "value": _json_value(value_of(request.app.state.config, definition)), "source": "config"}
    )


# -- the page -----------------------------------------------------------------------


_AVATAR_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif")


@router.get("/widget/api/my_avatar")
async def my_avatar(request: Request) -> Response:
    """The user's Matrix avatar, for the page to show what their profile
    would look like."""
    user = _session_user(request)
    synapse = request.app.state.synapse
    try:
        mxc = str((await synapse.get_profile(user)).get("avatar_url") or "")
        download = await synapse.download_media(mxc) if mxc else None
    except SynapseError:
        download = None
    if download is None or download.content_type.split(";", 1)[0].strip().lower() not in _AVATAR_TYPES:
        raise HTTPException(404, "No avatar")
    return Response(download.content, media_type=download.content_type, headers={
        "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
    })


@router.get("/widget/icon")
async def widget_icon(request: Request) -> Response:
    """The bot's avatar, as the page's icon. Fetched here because the
    homeserver URL the bridge uses is usually not one a browser can reach."""
    mxc = request.app.state.config.appservice.bot_avatar_mxc
    if not mxc:
        raise HTTPException(404, "No bot avatar configured")
    try:
        download = await request.app.state.synapse.download_media(mxc)
    except SynapseError as exc:
        raise HTTPException(502, "Could not fetch the bot's avatar") from exc
    if download is None:
        raise HTTPException(404, "No bot avatar")
    return Response(content=download.content, media_type=download.content_type, headers={"Cache-Control": "max-age=86400"})


@router.get("/widget/font/{name}")
async def widget_font(name: str) -> FileResponse:
    return font_response(name)


@lru_cache(maxsize=1)
def _hls_gzipped() -> bytes:
    return gzip.compress(_HLS_FILE.read_bytes())


@router.get("/widget/hls.js")
async def widget_hls(request: Request) -> Response:
    """hls.js (Apache-2.0), which plays Bluesky's videos."""
    headers = {"Cache-Control": "public, max-age=31536000, immutable", "Vary": "Accept-Encoding"}
    if "gzip" not in request.headers.get("accept-encoding", ""):
        return FileResponse(_HLS_FILE, media_type="text/javascript", headers=headers)
    return Response(_hls_gzipped(), media_type="text/javascript", headers={**headers, "Content-Encoding": "gzip"})


@router.get("/widget")
async def widget_page() -> HTMLResponse:
    return _PAGE.response()


@router.get("/widget/page/{name}")
async def widget_file(request: Request, name: str) -> Response:
    """The page's styles and script."""
    return _PAGE.file_response(request, name)


_PAGE = Page(build_page(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bluesky</title>
<link rel="icon" href="/widget/icon">
<style>
/*UI_CSS*/
  /* Bluesky: blue where Haven is green. */
  :root { --accent: #1083fe; --accent-hover: #0472e6; --accent-pressed: #0464c9; --accent-subtle: #e3f0ff; --accent-line: #a3cfff; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) { --accent: #4187eb; --accent-hover: #5e99f0; --accent-pressed: #7aacf4; --accent-subtle: #001e6f; --accent-line: #062d80; }
  }
  :root[data-theme="dark"] { --accent: #4187eb; --accent-hover: #5e99f0; --accent-pressed: #7aacf4; --accent-subtle: #001e6f; --accent-line: #062d80; }
</style>
</head>
<body>
  <div id="shell">
    <nav id="sidebar"><div id="sidebar-nav"></div></nav>
    <main id="content"><div id="app"></div></main>
  </div>
  <div id="toast" class="toast" role="status"></div>
  <button id="scroll-top-btn" class="round-btn scroll-top-btn" type="button" title="Scroll to top" aria-label="Scroll to top"></button>
  <button id="mobile-menu-btn" class="round-btn mobile-menu-btn" type="button" title="Menu" aria-label="Menu"></button>

<script>
(function () {
  "use strict";
  const params = new URLSearchParams(location.search);
  const widgetId = params.get("widgetId") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

/*UI_JS*/

/*DIRECT_JS*/

  const NAVIGATE_CAPABILITY = "org.matrix.msc2931.navigate";
  let reqCounter = 0;
  const pending = {};

  window.addEventListener("message", (event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.widgetId && widgetId && msg.widgetId !== widgetId) return;

    if (msg.api === "fromWidget" && msg.requestId && pending[msg.requestId] && "response" in msg) {
      const resolve = pending[msg.requestId];
      delete pending[msg.requestId];
      resolve(msg.response);
      return;
    }
    if (msg.api === "toWidget" && msg.action === "capabilities") {
      window.parent.postMessage(Object.assign({}, msg, { response: { capabilities: [NAVIGATE_CAPABILITY] } }), "*");
      return;
    }
    if (msg.api === "toWidget" && msg.action === "openid_credentials") {
      window.parent.postMessage(Object.assign({}, msg, { response: {} }), "*");
      if (openIdResolve) {
        const resolve = openIdResolve;
        openIdResolve = null;
        resolve(msg.data);
      }
      return;
    }
    if (msg.api === "toWidget" && msg.requestId) {
      window.parent.postMessage(Object.assign({}, msg, { response: {} }), "*");
    }
  });

  function sendFromWidget(action, data, timeoutMs) {
    return new Promise((resolve) => {
      const requestId = "req-" + (reqCounter++) + "-" + Date.now();
      let settled = false;
      pending[requestId] = (response) => {
        if (settled) return;
        settled = true;
        resolve(response);
      };
      window.parent.postMessage({ api: "fromWidget", widgetId, requestId, action, data: data || {} }, "*");
      if (timeoutMs) {
        setTimeout(() => {
          if (settled) return;
          settled = true;
          delete pending[requestId];
          resolve(null);
        }, timeoutMs);
      }
    });
  }

  function navigateViaWidgetApi(uri) {
    return sendFromWidget(NAVIGATE_CAPABILITY, { uri }, 2000);
  }

  document.addEventListener("click", (e) => {
    const anchor = e.target.closest('a[href^="https://matrix.to/#"]');
    if (!anchor) return;
    e.preventDefault();
    const uri = anchor.href;
    navigateViaWidgetApi(uri).then((response) => {
      if (!response || response.error) window.open(uri, "_blank", "noopener");
    });
  });

  let openIdResolve = null;

  async function getOpenIdToken() {
    const first = await sendFromWidget("get_openid", {}, 15000);
    if (first === null) throw new Error("Timed out waiting for the client to respond. Try Cancel below, or closing and reopening this widget.");
    if (first.state === "allowed") return first;
    if (first.state === "blocked") throw new Error("This client denied the identity request.");
    return new Promise((resolve, reject) => {
      openIdResolve = resolve;
      setTimeout(() => {
        if (openIdResolve) { openIdResolve = null; reject(new Error("Timed out waiting for approval.")); }
      }, 60000);
    });
  }

  sendFromWidget("content_loaded", {});


  let sessionId = null;
  // Someone of another homeserver without a grant here: the bridge loads
  // nothing for them, so only these are asked of it.
  let outsider = false;
  const FOR_OUTSIDERS = /^\/widget\/api\/(session|context|ping|my_avatar$|direct_login\/)/;

  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    if (tooOld(session) || !acceptSession(session)) throw new Error(NO_BRIDGE);
    sessionId = session.session_id; outsider = !!session.outsider;
  }

  // A bundled copy older than its bridge has to do without it.
  function tooOld(session) {
    if (!(session.api_min > WIDGET_API)) return false;
    bridge.absent = true;
    bridge.why = "old";
    sessionId = null;
    return true;
  }

  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  // Requests made before sign-in finishes wait for it, so the page can be
  // drawn meanwhile. Set by start().
  let signIn = null;

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    if (!sessionId && signIn && path !== "/widget/api/session") await signIn.done;
    if (bridge.absent) throw new Error(NO_BRIDGE);
    if (outsider && !FOR_OUTSIDERS.test(path)) throw new Error("That needs a profile.");
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    const body = opts.raw ? opts.raw : (opts.body ? JSON.stringify(opts.body) : undefined);
    const res = await fetch(bridge.url(path), { method: opts.method || "GET", headers, body });
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) {  }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw new Error(errorMessage(data, res.status));
    // What the bot says of it, after any "Done."
    if (Array.isArray(data.messages)) setTimeout(() => toast(data.messages.join("\n\n"), true), 50);
    return data;
  }

  function errorMessage(data, status) {
    const detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d) => (d && typeof d === "object" && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
    }
    if (detail && typeof detail === "object") {
      try { return JSON.stringify(detail); } catch (e) {}
    }
    return "Request failed (" + status + ")";
  }

  // -- where posts come from: Bluesky itself if the user allows it, or else the bridge --

  const SOURCES = ["public.api.bsky.app"];
  const permission = sourcePermission("bluesky-bridge-sources", "Load posts straight from Bluesky?",
    () => "Posts, threads and profiles come from the server below. Loaded straight from there, it sees your IP address, as Bluesky's media servers already do for pictures and videos. " + (outsider ? "They can't be shown here otherwise." : "Otherwise this bridge's server loads them for you."),
    () => outsider ? "Don't load" : "Use this server");

  // The bridge is asked if the user would rather, or Bluesky couldn't be.
  async function fromBluesky(load, viaBridge) {
    // What is asked depends on who they are.
    if (permission.choice(SOURCES) === null && !sessionId && signIn) await signIn.done.catch(() => {});
    const allowed = await permission.ask(SOURCES);
    if (!sessionId && signIn && !allowed) await signIn.done.catch(() => {});
    if (!allowed && outsider) throw new Error("Posts load straight from Bluesky. Allow that in Settings to see them.");
    if (!allowed) return viaBridge();
    try { return await load(); } catch (e) { if (outsider) throw e; return viaBridge(); }
  }

  // Which of posts are in Matrix isn't waited for: each card is told
  // (renderPostCard) if its post turns out to be.
  function lookUpInMatrix(posts) {
    if (!posts.length) return;
    const answer = api("/widget/api/known/posts", { method: "POST", body: { uris: posts.map((p) => p.uri) } })
      .then((data) => data.known, () => ({}));
    posts.forEach((post) => {
      post.lookup = answer.then((known) => {
        const found = known[post.uri];
        if (found) Object.assign(post, { already_imported: true, matrix_room_id: found.room_id, matrix_event_id: found.event_id });
        return !!found;
      });
    });
  }
  function loadTimeline(feed, cursor) {
    const viaBridge = () => api("/widget/api/browse/timeline?feed=" + encodeURIComponent(feed) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""));
    if (feed === "following") return viaBridge(); // asked as the user
    return fromBluesky(async () => {
      const data = await direct.timeline(feed, cursor);
      lookUpInMatrix(data.posts);
      return data;
    }, viaBridge);
  }
  function loadThread(uri) {
    return fromBluesky(async () => {
      const data = await direct.thread(uri);
      lookUpInMatrix(data.ancestors.concat([data.post], data.replies, data.replies.map((r) => r.op_reply)).filter(Boolean));
      return data;
    }, () => api("/widget/api/browse/thread?uri=" + encodeURIComponent(uri)));
  }
  function loadProfilePosts(actor, cursor) {
    return fromBluesky(async () => {
      const data = await direct.profilePosts(actor, cursor);
      lookUpInMatrix(data.posts);
      return data;
    }, () => api("/widget/api/browse/profile/posts?actor=" + encodeURIComponent(actor) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : "")));
  }
  function loadProfile(actor) {
    return fromBluesky(async () => {
      const profile = await direct.profile(actor.trim().replace(/^@/, ""));
      return Object.assign(profile, await api("/widget/api/known/account?did=" + encodeURIComponent(profile.did)).catch((e) => { if (!outsider) throw e; return {}; }));
    }, () => api("/widget/api/browse/profile?actor=" + encodeURIComponent(actor)));
  }
  function loadSearch(q) {
    const viaBridge = (accountsToo) => api("/widget/api/browse/search?q=" + encodeURIComponent(q) + (accountsToo ? "" : "&accounts_too=false"));
    return fromBluesky(async () => {
      const none = { posts: [], posts_need_profile: true };
      const [accounts, found] = await Promise.all([direct.accounts(q), known().has_profile ? viaBridge(false) : none]);
      return Object.assign({}, found, { accounts: accounts });
    }, () => viaBridge(true));
  }
  function loadFeedCatalog(feed) {
    const viaBridge = () => api("/widget/api/browse/feeds");
    // Following isn't asked about, so neither is what it could be switched to.
    if (feed === "following" && permission.choice(SOURCES) === null) return viaBridge();
    return fromBluesky(async () => ({
      builtin: [
        { id: "following", label: "Following", available: known().has_profile !== false },
        { id: "discover", label: "Discover", available: true },
      ],
      suggested: await direct.suggestedFeeds(),
    }), viaBridge);
  }
  function loadFeedInfo(reference) {
    return fromBluesky(() => direct.feedInfo(reference), () => api("/widget/api/browse/feed_info?feed=" + encodeURIComponent(reference)));
  }

  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      await api(path, { method: "POST", body: body || {} });
      toast("Done.", true);
      await loadContext();
    } catch (e) {
      toast(e.message, false);
    } finally {
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  let ctx = null;
  // Until ctx arrives, the parts of the last visit's that the page is drawn with.
  const HINTS_STORAGE_KEY = "bluesky-bridge-hints";
  const hints = recall(HINTS_STORAGE_KEY);
  function known() { return ctx || hints; }

  const NO_BRIDGE = "That needs a Bluesky bridge, and there's none for your homeserver here.";
  // What the bridge would say of someone it doesn't serve, said by the page
  // itself where there is no bridge.
  function localContext() {
    const user = userFromAddress(params);
    const localpart = user.slice(1, user.indexOf(":")), server = user.slice(user.indexOf(":") + 1);
    const label = localpart.toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
    return {
      matrix_user_id: user, is_admin: false, has_profile: false, has_profile_room: false, can_import: false,
      profile: { access: "none", handle: user ? "@" + label + "." + server : "", problem: null, custom: false, display_name: localpart },
      own_handle: null, identities: [], max_identities: 0, handle_example: "", domain: "", backfill_default_count: 0, command_prefix: "]",
      no_bridge: bridge.why || "none",
    };
  }
  function rememberHints() {
    remember(HINTS_STORAGE_KEY, { is_admin: ctx.is_admin, has_profile: ctx.has_profile, can_import: ctx.can_import });
  }
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "public" },
    { id: "profile", label: "Profile", icon: "user-profile-solid" },
    { id: "settings", label: "Settings", icon: "settings" },
    { id: "admin", label: "Admin", icon: "admin" },
  ];
  let currentTab = "home";
  // A profile or thread drilled into from any tab; "Back" returns to the tab.
  let profileView = null;
  let threadView = null;
  // The "New identity" page, drawn over the tab like those two.
  let createIdentityView = false;
  let adminSubTab = "access";
  let settingsSubTab = "general";
  let mobileMenuOpen = false;

  // -- identity (sidebar card) ----------------------------------------------------

  let identityState = { profile: null };

  // Asks Bluesky, so nothing waits for it: until it answers, the sidebar
  // shows the handle.
  async function loadIdentityState() {
    if (!ctx.has_profile) { identityState = { profile: null }; return; }
    try { identityState.profile = await api("/widget/api/profile"); } catch (e) { return; }
    renderSidebar();
  }

  function clearOverlays() {
    profileView = null; threadView = null; createIdentityView = false;
  }

  function identities() { return (ctx && ctx.identities) || []; }

  // Admins may have any number, as the command allows.
  function canCreateMore() {
    return ctx.has_profile && (ctx.is_admin || identities().length < ctx.max_identities);
  }

  function renderIdentityCard(bar) {
    if (!ctx) return;
    if (!ctx.has_profile) {
      bar.appendChild(identityCard(icon("plus"), ctx.profile.access === "eligible" ? "Create profile" : "No profile", "", openProfileTab));
      return;
    }
    const p = identityState.profile || {};
    const name = p.display_name || p.handle || ctx.own_handle || "";
    const others = identities().filter((i) => !i.active);
    // Nothing to choose with one identity and no room for another.
    const hasDropdownContent = others.length > 0 || canCreateMore();
    bar.appendChild(identityCard(avatarEl(p.avatar_url, name), name || "…", "@" + (p.handle || ctx.own_handle || ""),
      hasDropdownContent ? () => openIdentitySwitchModal(others) : null));
  }

  function switchIdentity(i, btn) {
    if (btn) btn.disabled = true;
    return api("/widget/api/identities/switch", { method: "POST", body: { identity: String(i.number) } })
      .then(() => loadContext()).catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }

  function openIdentitySwitchModal(others) {
    const body = modalBody("Switch identity");
    const list = el("div", { class: "menu-list" });
    others.forEach((i) => {
      list.appendChild(el("button", { class: "nav-item", type: "button", onclick: () => { closeModal(); switchIdentity(i); } },
        [icon("user-profile"), el("span", { class: "label", text: "@" + i.handle })]));
    });
    if (canCreateMore()) {
      list.appendChild(el("button", { class: "nav-item", type: "button", onclick: () => { closeModal(); openCreateIdentity(); } },
        [icon("plus"), el("span", { class: "label", text: "New identity" })]));
    }
    body.appendChild(list);
    openModal(body);
  }

  function openCreateIdentity() {
    clearOverlays();
    createIdentityView = true;
    mobileMenuOpen = false;
    render();
  }

  function renderCreateIdentityPage(app) {
    const page = bleedPage(() => { createIdentityView = false; render(); });
    const error = errorBox();
    const input = el("input", { type: "text", onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); submitBtn.click(); } } });
    const submitBtn = primaryButton("Create", () => {
      error.hide();
      if (!input.value.trim()) { error.show("Choose a handle first."); return; }
      submitBtn.disabled = true;
      api("/widget/api/create_profile", { method: "POST", body: { custom_id: input.value.trim() } })
        .then((data) => {
          if (!data.created) { error.show((data.messages || []).join(" ") || "It wasn't created."); return; }
          toast("Identity created.", true);
          createIdentityView = false;
          return loadContext();
        })
        .catch((e) => error.show(e.message))
        .finally(() => { submitBtn.disabled = false; });
    });
    const limit = ctx.is_admin ? "" : " You can have " + ctx.max_identities + " in all.";
    page.appendChild(el("div", { class: "pad" }, [
      el("h2", { text: "New identity" }),
      el("div", { class: "sub", text: "Pick a handle: letters, numbers and hyphens. It becomes your Bluesky handle, like " +
        (ctx.handle_example || "name." + ctx.domain) + ", and gets its own Profile Room." + limit }),
      el("div", { class: "row" }, [field("handle", input), submitBtn]),
      error,
    ]));
    app.appendChild(page);
    setTimeout(() => input.focus(), 0);
  }

  function renderSidebar() {
    document.getElementById("shell").classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar-nav");
    bar.innerHTML = "";
    bar.appendChild(navItem("close", "Close", false, () => { mobileMenuOpen = false; render(); }, "menu-close"));
    const anyOverlayShowing = !!(profileView || threadView || createIdentityView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !known().is_admin) return;
      bar.appendChild(navItem(t.icon, t.label, !anyOverlayShowing && t.id === currentTab, () => {
        currentTab = t.id;
        clearOverlays();
        mobileMenuOpen = false;
        render();
      }));
    });
    renderIdentityCard(bar);
  }

  function placeholder(app, text) {
    app.appendChild(el("div", { class: "placeholder", text: text }));
  }

  function render() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (connectError) { renderConnectError(app); return; }

    const goingToHome = !profileView && !threadView && !createIdentityView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }

    if (goingToHome) { renderHomeTimeline(app); return; }
    if (!ctx) { app.appendChild(connectingNode()); return; }
    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (createIdentityView) { renderCreateIdentityPage(app); return; }
    if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin" && ctx.is_admin) renderAdminTab(app);
    else renderHomeTimeline(app);
  }

  // -- Home: Bluesky feeds --------------------------------------------------------

  function importPost(post, btn, onDone) {
    if (btn) btn.disabled = true;
    api("/widget/api/import", { method: "POST", body: { url: post.uri } })
      .then((data) => {
        toast("Imported.", true);
        post.already_imported = true;
        post.matrix_room_id = data.room_id;
        post.matrix_event_id = data.event_id;
        if (onDone) onDone();
      })
      .catch((e) => { toast(e.message, false); })
      .finally(() => { if (btn) btn.disabled = false; });
  }

  // A card that re-renders itself in place after an import, wherever it sits.
  function renderLiveCard(post, opts) {
    const holder = { node: null };
    function onChange() {
      const fresh = renderLiveCard(post, opts);
      holder.node.replaceWith(fresh);
      holder.node = fresh;
    }
    holder.node = renderPostCard(post, onChange, opts);
    return holder.node;
  }

  // Cards drawn before the context came, which says who may import.
  let drawnEarly = [];
  function contextKnown() {
    const early = drawnEarly;
    drawnEarly = [];
    if (ctx.can_import !== hints.can_import) early.forEach((redraw) => redraw());
  }
  function renderPostCard(post, onChange, opts) {
    if (!ctx) drawnEarly.push(onChange);
    if (post.lookup) {
      const lookup = post.lookup;
      post.lookup = null;
      lookup.then((found) => { if (found) onChange(); });
    }
    const relations = [];
    if (post.in_reply_to) {
      const hint = post.reply_hint_display_name || post.reply_hint_handle;
      relations.push(relationLine("↩", "reply to", hint || "", "", hint ? "'s post" : " a post", () => openThreadView(post.in_reply_to)));
    }
    const embeds = [];
    const x = post.external, q = post.quote, b = post.reposted_by;
    if (x) embeds.push(linkCard({ url: x.uri, title: x.title, description: x.description, thumb: x.thumb }));
    if (q) {
      embeds.push(quoteCard({
        avatar: q.author.avatar_url, name: q.author.display_name, handle: "@" + q.author.handle,
        time: q.created_at, html: q.content_html, onclick: () => openThreadView(q.uri),
      }));
    }
    const counts = post.counts || { replies: 0, reposts: 0, likes: 0 };
    return postCard({
      avatar: post.author.avatar_url, name: post.author.display_name, handle: "@" + post.author.handle,
      onAuthor: () => openAccountProfile(post.author.did || post.author.handle),
      repostedBy: b ? { avatar: b.avatar_url, name: b.display_name || b.handle, handle: "@" + b.handle, onclick: () => openAccountProfile(b.did || b.handle) } : null,
      time: post.created_at, url: post.url, openTitle: "Open on Bluesky",
      relations: relations, html: post.content_html, focused: !!(opts && opts.focused), embeds: embeds,
      onOpen: () => openThreadView(post.uri),
      media: (post.media || []).map((m) => ({
        type: m.type, url: m.url, full: m.full_url, description: m.description, poster: m.poster, aspect: m.aspect,
        start: m.type === "video" ? (video, fail) => playStream(video, m.url, fail) : null,
      })),
      counts: [
        { icon: "reply", count: counts.replies, title: "Replies" },
        { icon: "restart", count: counts.reposts, title: "Reposts and quotes" },
        { icon: "thumb-up", count: counts.likes, title: "Likes" },
      ],
      actions: [post.already_imported
        ? postActionLink("View on Matrix", matrixToUrl(post.matrix_room_id, post.matrix_event_id))
        : known().can_import
          ? postAction("download", "Import", "Import", (e) => importPost(post, e.currentTarget, onChange))
          : postActionLink("Open on Bluesky", post.url)],
    });
  }

  // Bluesky's videos are HLS streams: hls.js plays them, loaded with the
  // first one played. Without it (iOS), the browser plays HLS itself.
  let hlsLoad = null;
  function loadHls() {
    if (!hlsLoad) {
      hlsLoad = new Promise((resolve, reject) => {
        const script = el("script", { src: (BUNDLED ? "" : "/widget/") + "hls.js?v=/*HLS_VERSION*/" });
        script.onload = () => window.Hls ? resolve(window.Hls) : reject(new Error("hls.js didn't load"));
        script.onerror = () => { script.remove(); reject(new Error("hls.js didn't load")); };
        document.head.appendChild(script);
      });
      hlsLoad.catch(() => { hlsLoad = null; });
    }
    return hlsLoad;
  }
  async function playStream(video, url, fail) {
    const play = () => { const p = video.play(); if (p) p.catch(() => {}); };
    const native = () => {
      if (!video.canPlayType("application/vnd.apple.mpegurl")) { fail(); return; }
      video.addEventListener("error", fail, { once: true });
      video.src = url;
      play();
    };
    let Hls;
    try { Hls = await loadHls(); } catch (e) { native(); return; }
    if (!video.isConnected) return;
    if (!Hls.isSupported()) { native(); return; }
    // A higher first guess at the connection's speed than hls.js's own: most
    // videos are too short to start blurry and improve.
    const hls = new Hls({ maxBufferLength: 30, capLevelToPlayerSize: true, abrEwmaDefaultEstimate: 5000000 });
    // A video taken off the page (another section opened) stops loading.
    const gone = new MutationObserver(() => { if (!video.isConnected) stop(); });
    function stop() { gone.disconnect(); hls.destroy(); }
    gone.observe(document.body, { childList: true, subtree: true });
    let recovered = false;
    hls.on(Hls.Events.ERROR, (_, data) => {
      if (!data.fatal) return;
      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !recovered) { recovered = true; hls.recoverMediaError(); return; }
      stop();
      fail();
    });
    hls.loadSource(url);
    hls.attachMedia(video);
    play();
  }

  let homeState = null;
  let refreshHome = null; // redraws the Home feed on screen
  let refreshHomeMenu = null; // and its menu, once ctx is there
  let feedCatalog = null;

  // -- feed picker: the built-in feeds, suggested feeds, and the user's own
  // added feeds, kept in localStorage (this browser only). ------------------------

  const BROWSE_FEEDS_STORAGE_KEY = "bluesky-bridge-browse-feeds";
  const BROWSE_CHOICE_STORAGE_KEY = "bluesky-bridge-browse-feed";

  function loadUserFeeds() {
    try {
      const raw = localStorage.getItem(BROWSE_FEEDS_STORAGE_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter((f) => f && typeof f.uri === "string" && f.uri.indexOf("at://") === 0) : [];
    } catch (e) { return []; }
  }
  function saveUserFeeds(list) {
    try { localStorage.setItem(BROWSE_FEEDS_STORAGE_KEY, JSON.stringify(list)); } catch (e) {}
  }
  function addUserFeed(feed) {
    const list = loadUserFeeds().filter((f) => f.uri !== feed.uri);
    list.push({ uri: feed.uri, display_name: feed.display_name, avatar_url: feed.avatar_url || null });
    saveUserFeeds(list);
  }
  function removeUserFeed(uri) {
    saveUserFeeds(loadUserFeeds().filter((f) => f.uri !== uri));
  }
  function loadFeedChoice() {
    try { return localStorage.getItem(BROWSE_CHOICE_STORAGE_KEY) || "discover"; } catch (e) { return "discover"; }
  }
  function saveFeedChoice(feed) {
    try { localStorage.setItem(BROWSE_CHOICE_STORAGE_KEY, feed); } catch (e) {}
  }

  // The built-in feeds, the user's own, suggested ones, then "Add feed".
  function feedOptions(selected, onAdded) {
    const seen = new Set();
    const options = ((feedCatalog && feedCatalog.builtin) || [
      { id: "following", label: "Following", available: known().has_profile !== false },
      { id: "discover", label: "Discover", available: true },
    ]).map((f) => {
      seen.add(f.id);
      return { value: f.id, label: f.label, note: f.available ? "" : "needs a Bluesky identity" };
    });
    const own = loadUserFeeds().filter((f) => !seen.has(f.uri)).map((f) => { seen.add(f.uri); return { value: f.uri, label: f.display_name || f.uri }; });
    const suggested = ((feedCatalog && feedCatalog.suggested) || []).filter((f) => !seen.has(f.uri)).map((f) => {
      seen.add(f.uri);
      return { value: f.uri, label: f.display_name, note: f.creator_handle ? "by @" + f.creator_handle : "" };
    });
    if (selected && !seen.has(selected)) options.push({ value: selected, label: selected });
    if (own.length) own[0].heading = "Your feeds";
    if (suggested.length) suggested[0].heading = "Suggested feeds";
    return options.concat(own, suggested, [{ value: "__add__", label: "Add feed…", separated: true, action: () => openAddFeedModal(onAdded) }]);
  }

  function openAddFeedModal(onAdded, initial) {
    const body = modalBody("Add a feed");
    const input = el("input", { type: "text", placeholder: "https://bsky.app/profile/…/feed/…", value: initial || "" });
    const error = errorBox();
    const preview = el("div", { class: "section" });
    body.appendChild(el("div", { class: "sub", text: "Paste a feed's link from bsky.app (or its at:// address)." }));
    function lookUp(btn) {
      const value = input.value.trim();
      if (!value) return;
      error.hide();
      preview.innerHTML = "";
      if (btn) btn.disabled = true;
      loadFeedInfo(value)
        .then((feed) => {
          preview.appendChild(el("div", { class: "list-item" }, [
            avatarEl(feed.avatar_url, feed.display_name),
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: feed.display_name }),
              el("div", { class: "handle", text: feed.creator_handle ? "by @" + feed.creator_handle : feed.uri }),
              feed.description ? el("div", { class: "handle", text: feed.description }) : null,
            ]),
            primaryButton("Add", () => {
              addUserFeed(feed);
              closeModal();
              toast("Added " + feed.display_name + ".", true);
              onAdded(feed.uri);
            }),
          ]));
        })
        .catch((e) => error.show(e.message))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") lookUp(null); });
    body.appendChild(el("div", { class: "row" }, [field("Feed", input), plainButton("Look up", (e) => lookUp(e.currentTarget))]));
    body.appendChild(error);
    body.appendChild(preview);
    openModal(body);
    setTimeout(() => input.focus(), 0);
    if (initial) lookUp(null);
  }

  function renderAccountResults(container, accounts) {
    accounts.forEach((a) => {
      container.appendChild(el("div", {
        class: "list-item clickable", onclick: () => openAccountProfile(a.did || a.handle),
      }, [
        avatarEl(a.avatar_url, a.display_name),
        el("div", { class: "meta" }, [
          el("div", { class: "name", text: a.display_name }),
          el("div", { class: "handle", text: "@" + a.handle }),
        ]),
      ]));
    });
  }

  function renderHomeTimeline(app) {
    const newState = (feed) => ({ feed: feed, cursor: "", posts: [], loading: false, done: false, failed: null, needsProfile: false, scrollY: 0 });
    if (!homeState) homeState = newState(loadFeedChoice());
    const state = homeState;

    const search = searchField("Search accounts and posts, or paste a bsky.app link", () => runSearch());
    const searchInput = search.input;
    const searchResults = el("div");
    function switchToFeed(f) {
      homeState = newState(f); // a page of the old feed still loading goes nowhere
      saveFeedChoice(f);
      render();
    }
    const feedSelect = dropdown(feedOptions(state.feed, switchToFeed), state.feed, switchToFeed, "Feed");
    refreshHomeMenu = () => feedSelect.setOptions(feedOptions(state.feed, switchToFeed));
    function loadCatalog() {
      if (!feedCatalog) loadFeedCatalog(state.feed).then((data) => { feedCatalog = data; feedSelect.setOptions(feedOptions(state.feed, switchToFeed)); }).catch(() => {});
    }
    loadCatalog();

    async function runSearch() {
      const q = searchInput.value.trim();
      if (!q) return;
      searchResults.innerHTML = "";
      if (/^(https?:\/\/|at:\/\/)/i.test(q)) {
        searchInput.value = "";
        if (/\/feed\/|app\.bsky\.feed\.generator/.test(q)) { openAddFeedModal(switchToFeed, q); return; }
        if (/\/post\/|app\.bsky\.feed\.post/.test(q)) { openThreadView(q); return; }
        const m = q.match(/\/profile\/([^/?#]+)/);
        if (m) { openAccountProfile(decodeURIComponent(m[1])); return; }
        toast("That isn't a Bluesky post, profile or feed link.", false);
        return;
      }
      searchResults.appendChild(el("div", { class: "muted", text: "Searching…" }));
      try {
        const data = await loadSearch(q);
        searchResults.innerHTML = "";
        if (data.accounts.length) {
          searchResults.appendChild(el("h2", { text: "Accounts" }));
          renderAccountResults(searchResults, data.accounts);
        }
        if (data.posts.length) {
          searchResults.appendChild(el("h2", { text: "Posts" }));
          const box = el("div", { class: "feed section" });
          data.posts.forEach((p) => box.appendChild(renderLiveCard(p)));
          searchResults.appendChild(box);
        } else if (data.posts_need_profile) {
          searchResults.appendChild(el("div", { class: "muted", text: "Searching posts needs a Bluesky identity here." }));
        }
        if (!data.accounts.length && !data.posts.length) {
          searchResults.appendChild(el("div", { class: "muted", text: "Nothing found." }));
        }
        searchResults.appendChild(el("div", { class: "row" }, [
          plainButton("Clear results", () => { searchResults.innerHTML = ""; searchInput.value = ""; }),
        ]));
      } catch (err) {
        searchResults.innerHTML = "";
        if (err.undecided) searchResults.appendChild(loadFailed(err, runSearch)); else toast(err.message, false);
      }
    }
    const browseRow = [feedSelect];
    if (loadUserFeeds().some((f) => f.uri === state.feed)) {
      browseRow.push(dangerButton("Remove", withConfirm("Remove this feed from your list?", () => {
        removeUserFeed(state.feed);
        switchToFeed("discover");
      })));
    }
    app.appendChild(el("div", { class: "row" }, [search, primaryButton("Go", runSearch)]));
    app.appendChild(searchResults);
    app.appendChild(el("div", { class: "row" }, browseRow));

    const feed = el("div", { class: "feed" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    const cards = new Map();
    function feedNodes() {
      const nodes = [];
      if (state.needsProfile) {
        nodes.push(el("div", { class: "placeholder" }, [
          el("div", { class: "sub", text: "The Following feed needs a Bluesky identity here." }),
          primaryButton("Get one", openProfileTab),
        ]));
        return nodes;
      }
      if (!state.posts.length && !state.loading && !state.failed) {
        nodes.push(el("div", { class: "placeholder", text: "Nothing to show yet." }));
        return nodes;
      }
      state.posts.forEach((p) => {
        if (!cards.has(p)) cards.set(p, renderPostCard(p, () => { cards.delete(p); renderFeedList(); }));
        nodes.push(cards.get(p));
      });
      if (state.loading && !sessionId && !bridge.absent && (state.feed === "following" || permission.choice(SOURCES) !== true)) nodes.push(connectingNode());
      else if (state.loading) { for (let i = 0; i < 3; i++) nodes.push(skeletonCard()); }
      else if (state.failed) nodes.push(loadFailed(state.failed, retryLoad));
      return nodes;
    }
    function renderFeedList() { syncChildren(feed, feedNodes()); }
    refreshHome = renderFeedList;
    function retryLoad() { state.failed = null; loadMore(); loadCatalog(); }
    // Answered meanwhile, in Settings.
    if (state.failed && state.failed.undecided && state.failed.answered()) state.failed = null;

    async function loadMore() {
      if (state.loading || state.done || state.failed) return;
      state.loading = true;
      renderFeedList();
      try {
        const data = await loadPage(() => loadTimeline(state.feed, state.cursor));
        state.needsProfile = !!data.needs_profile;
        state.cursor = data.cursor || "";
        state.done = !data.cursor;
        const seenUris = new Set(state.posts.map((p) => p.uri));
        state.posts = state.posts.concat(data.posts.filter((p) => {
          if (seenUris.has(p.uri)) return false;
          seenUris.add(p.uri);
          return true;
        }));
      } catch (e) {
        state.failed = e;
      } finally {
        state.loading = false;
        if (state === homeState) refreshHome();
      }
    }

    renderFeedList();

    function restoreScroll() {
      if (!state.scrollY) return;
      requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, state.scrollY)));
    }
    if (!state.posts.length) {
      loadMore().then(restoreScroll);
    } else {
      restoreScroll();
    }

    if (window.__homeScrollHandler) window.removeEventListener("scroll", window.__homeScrollHandler);
    window.__homeScrollHandler = () => { state.scrollY = window.scrollY; };
    window.addEventListener("scroll", window.__homeScrollHandler);

    if (window.__timelineObserver) window.__timelineObserver.disconnect();
    window.__timelineObserver = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMore(); });
    window.__timelineObserver.observe(sentinel);
  }

  // -- full-page profile (your own, or any account) ----------------------------------

  function renderProfilePostFeed(page, actor) {
    const feed = el("div", { class: "feed" });
    const sentinel = el("div");
    page.appendChild(el("div", { class: "profile-body" }, [feed, sentinel]));
    let cursor = "", loading = false, done = false, failure = null;
    function loadMorePosts(retry) {
      if (loading || done || (failure && !retry)) return;
      loading = true;
      if (failure) { failure.remove(); failure = null; }
      loadPage(() => loadProfilePosts(actor, cursor))
        .then((data) => {
          if (!data.posts.length && !cursor) feed.appendChild(el("div", { class: "muted", text: "No posts yet." }));
          data.posts.forEach((post) => feed.appendChild(renderLiveCard(post)));
          cursor = data.cursor || "";
          done = !cursor;
        })
        .catch((e) => {
          failure = loadFailed(e, () => loadMorePosts(true));
          feed.appendChild(failure);
        })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openImportFollowsModal() {
    const handleInput = el("input", { type: "text", placeholder: "your-old-account.bsky.social" });
    const fileInput = el("input", { type: "file", accept: ".csv,.txt,text/plain,text/csv" });
    const body = modalBody("Import follows");
    [
      el("div", { class: "sub", text: "Follow everyone another Bluesky account follows, your old account say." }),
      el("div", { class: "row" }, [
        field("Their handle", handleInput),
        primaryButton("Import their follows", (e) => {
          const handle = handleInput.value.trim();
          if (!handle) { toast("Enter a handle first.", false); return; }
          e.target.disabled = true;
          api("/widget/api/import_follows_from", { method: "POST", body: { handle: handle } })
            .then(() => { toast("Importing. A summary will be posted in your Notifications Room when it's done.", true); closeModal(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { e.target.disabled = false; });
        }),
      ]),
      el("div", { class: "sub", text: "Or a file listing handles, DIDs or bsky.app profile links, one per line." }),
      el("div", { class: "row" }, [fileInput]),
      modalActions([
        primaryButton("Import file", async (e) => {
          const file = fileInput.files[0];
          if (!file) { toast("Choose a file first.", false); return; }
          e.target.disabled = true;
          try {
            const result = await api("/widget/api/import_follows", {
              method: "POST", headers: { "Content-Type": "text/plain" }, raw: file,
            });
            toast("Importing " + result.count + " follows. A summary will be posted in your Notifications Room when it's done.", true);
            closeModal();
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
      ]),
    ].forEach((node) => body.appendChild(node));
    openModal(body);
  }

  function openAccountProfile(actor) {
    if (!actor) return;
    clearOverlays();
    profileView = { actor: actor };
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function openThreadView(uri) {
    if (!uri) return;
    clearOverlays();
    threadView = { uri: uri };
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function uploadImage(path, file) {
    return api(path, { method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file });
  }

  // -- without a profile -----------------------------------------------------------

  const REPOSITORY = "https://github.com/Haven-Organization/matrix-appservice-atproto";
  function openProfileTab() { currentTab = "profile"; clearOverlays(); mobileMenuOpen = false; render(); }
  let myAvatar = null;
  function loadMyAvatar() {
    if (!myAvatar) {
      myAvatar = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_avatar"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myAvatar;
  }
  function renderNoProfile(app, options) {
    const p = ctx.profile;
    app.appendChild(profileAd(Object.assign({
      network: "Bluesky", name: p.display_name, handle: p.handle, avatar: loadMyAvatar(), access: p.access, problem: p.problem, custom: p.custom,
      domain: ctx.domain, server: (ctx.matrix_user_id || ctx.user || "").replace(/^[^:]*:/, ""), pitch: "With a Bluesky bridge, you can post to Matrix and Bluesky all with one account.", repository: REPOSITORY,
    }, options)));
  }

  function renderOwnProfileTab(app) {
    if (!ctx.can_import) {
      renderNoProfile(app, { onDefault: withConfirm(
        ctx.has_profile ? "Create your Profile Room?" : "Create your Bluesky identity? It is registered publicly and permanently.",
        (btn) => doAction("/widget/api/create_profile", {}, btn)) });
      return;
    }
    const page = bleedPage(null);
    page.appendChild(loadingNote());
    app.appendChild(page);

    function refresh() {
      return api("/widget/api/profile").then((s) => { identityState.profile = s; renderSidebar(); renderOwn(s); });
    }
    function afterUpload(promise, what) {
      promise.then(() => { toast(what + " updated.", true); return refresh(); }).catch((err) => toast(err.message, false));
    }
    function renderOwn(s) {
      page.innerHTML = "";
      const extra = [];
      if (!s.indexed) {
        extra.push(el("div", { class: "sub", text: "Bluesky doesn't show this account yet. It appears once your first post or profile change reaches the network." }));
      }
      if (!s.room_id) extra.push(el("div", { class: "sub", text: "Link a Profile Room (Settings) to edit your profile." }));
      extra.push(el("div", { class: "row" }, [
        s.room_id ? small(primaryButton("Edit profile", () => openEditProfile(s, refresh))) : null,
        s.room_id ? small(linkButton("Open your Profile Room", matrixToUrl(s.room_id, null))) : null,
      ]));
      extra.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: "View on Bluesky" }));
      page.appendChild(profileHeader({
        banner: s.banner_url,
        onBanner: s.room_id ? (file) => afterUpload(uploadImage("/widget/api/upload_banner?room_id=" + encodeURIComponent(s.room_id), file), "Banner") : null,
        avatar: s.avatar_url,
        onAvatar: s.room_id ? (file) => afterUpload(uploadImage("/widget/api/upload_avatar", file), "Avatar") : null,
        name: s.display_name || s.handle, handle: "@" + s.handle, bio: s.bio_html, extra: extra,
        top: [el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Followers: " + s.followers_count }),
          el("div", { class: "profile-stat clickable", text: "Following: " + s.follows_count, title: "Following", onclick: openFollowingList }),
          el("div", { class: "profile-stat", text: "Posts: " + s.posts_count }),
        ])],
      }));
      const more = el("div", { class: "profile-body" });
      renderIdentitiesCard(more);
      page.appendChild(more);
      if (s.indexed) renderProfilePostFeed(page, s.did);
    }
    refresh().catch(() => {
      page.innerHTML = "";
      page.appendChild(loadingNote("Couldn't load your profile."));
    });
  }

  // Every identity of the user's, the active one marked, as "]id list".
  function renderIdentitiesCard(page) {
    const list = el("div", { class: "list" });
    identities().forEach((i) => {
      const who = "@" + i.handle;
      list.appendChild(el("div", { class: "list-item" }, [
        el("div", { class: "meta" }, [
          el("div", { class: "name wrap" }, [el("span", { text: who }), i.active ? badge("active", true) : null]),
          el("div", { class: "note", text: "Identity " + i.number + (i.has_profile_room ? "" : " · no Profile Room") }),
        ]),
        i.active ? null : small(plainButton("Switch", (e) => switchIdentity(i, e.currentTarget))),
        i.profile_room ? small(linkButton("Open room", matrixToUrl(i.profile_room, null))) : null,
        i.profile_room ? moreMenu([
          { label: "Unlink profile", danger: true, confirm: unlinkProfile(who), run: (btn) => roomAction("/widget/api/unlink_profile", i.profile_room, null, btn, loadContext) },
          { label: "Delete profile", danger: true, confirm: deleteProfile(who), run: (btn) => roomAction("/widget/api/delete_profile", i.profile_room, null, btn, loadContext) },
        ], who + " actions") : null,
      ]));
    });
    const children = [el("div", { class: "sub", text: "Your active identity is the one that posts, follows and replies for you outside your Profile Rooms. In a Profile Room, that room's identity does." }), list];
    if (canCreateMore()) children.push(el("div", { class: "row" }, [plainButton("New identity", openCreateIdentity)]));
    page.appendChild(section("Your identities", children));
  }

  function openEditProfile(s, onSaved) {
    const nameInput = el("input", { type: "text", value: s.room_name || "", maxlength: "64" });
    const bioInput = el("textarea", { rows: "3", maxlength: "256" });
    bioInput.value = s.room_topic || "";
    const body = modalBody("Edit profile");
    [
      el("div", { class: "sub", text: "Your display name and bio are your Profile Room's name and topic." }),
      el("div", { class: "row" }, [field("Display name", nameInput)]),
      el("div", { class: "row" }, [field("Bio", bioInput)]),
      modalActions([
        plainButton("Cancel", closeModal),
        primaryButton("Save", (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          api("/widget/api/profile", { method: "POST", body: { display_name: nameInput.value, bio: bioInput.value } })
            .then(() => { toast("Profile updated.", true); closeModal(); return onSaved(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { btn.disabled = false; });
        }),
      ]),
    ].forEach((node) => body.appendChild(node));
    openModal(body);
  }

  function renderProfilePage(app, view) {
    const page = bleedPage(() => { profileView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    function profileAction(path, p, btn) {
      if (btn) btn.disabled = true;
      return api(path, { method: "POST", body: { handle: p.handle || p.did } })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderAccount(p) {
      content.innerHTML = "";
      const top = [];
      const other = ctx.has_profile && !p.is_self && !p.is_local;
      if (p.is_self || p.is_local) top.push(badge(p.is_self ? "You" : "On this server", true));
      if (p.room_id) top.push(small(linkButton("View on Matrix", matrixToUrl(p.room_id, null))));
      if (other) {
        top.push(small(plainButton("Chat", (e) => profileAction("/widget/api/chat", p, e.currentTarget))));
        top.push(small(p.is_following
          ? dangerButton("Unfollow", (e) => profileAction("/widget/api/unfollow", p, e.currentTarget))
          : primaryButton("Follow", (e) => profileAction("/widget/api/follow", p, e.currentTarget))));
        if (p.room_id && ctx.is_admin) top.push(moreMenu([{ label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", p.room_id, null, btn) }], "More"));
      }
      const extra = [el("div", { class: "sub", text: p.followers_count + " followers · " + p.follows_count + " following · " + p.posts_count + " posts" })];
      if (other) {
        extra.push(el("div", { class: "row" }, [
          small(p.is_blocked
            ? plainButton("Unblock", (e) => profileAction("/widget/api/unblock", p, e.currentTarget))
            : dangerButton("Block", withConfirm(
                "Block @" + p.handle + "? This also unfollows them.",
                (btn) => profileAction("/widget/api/block", p, btn)
              ))),
        ]));
        if (p.room_id && (p.is_following || ctx.is_admin)) {
          extra.push(el("div", { class: "row" }, backfillItems(p.room_id).filter(Boolean).map((it) => small(plainButton(it.label.replace("…", ""), (e) => it.run(e.currentTarget))))));
        }
      }
      extra.push(el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on Bluesky" }));
      content.appendChild(profileHeader({
        banner: p.banner_url, avatar: p.avatar_url, name: p.display_name, handle: "@" + p.handle, bio: p.bio_html, top: top, extra: extra,
      }));
      renderProfilePostFeed(content, p.did);
    }
    function refresh() {
      return loadProfile(view.actor).then((p) => { renderAccount(p); return p; });
    }
    refresh().catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that profile.", render));
    });
  }

  // -- thread view (ancestors up to the root, the post, its replies) -------

  function renderThreadPage(app, view) {
    const page = bleedPage(() => { threadView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    loadThread(view.uri).then((data) => {
      content.innerHTML = "";
      if (!data.post) { content.appendChild(loadingNote("Couldn't load that post.")); return; }
      content.appendChild(threadLayout(
        (data.ancestors || []).map((p) => renderLiveCard(p)),
        renderLiveCard(data.post, { focused: true }),
        (data.replies || []).map((reply) => ({ post: renderLiveCard(reply), answer: reply.op_reply ? renderLiveCard(reply.op_reply) : null }))));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that thread.", render));
    });
  }

  function openFollowingList() {
    const body = modalBody("Following");
    const content = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    body.appendChild(content);
    openModal(body);
    function load() {
      api("/widget/api/following").then((data) => {
        content.innerHTML = "";
        content.appendChild(el("div", { class: "sub", text: "Accounts followed through this bridge." }));
        content.appendChild(el("div", { class: "row" }, [small(plainButton("Import Follows", () => openImportFollowsModal()))]));
        if (!data.following.length) { content.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        content.appendChild(el("div", { class: "list" }, data.following.map((f) =>
          el("div", { class: "list-item" }, [
            el("span", { class: "grow name clickable", text: "@" + f.handle, onclick: () => { closeModal(); openAccountProfile(f.did); } }),
            small(plainButton("Unfollow", (e) => doAction("/widget/api/unfollow", { handle: f.did }, e.currentTarget).then(load))),
          ])
        )));
      }).catch(() => { content.innerHTML = ""; content.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  // -- Room recovery -------------------------------------------------------

  const _RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  // What else there is to do with one of these rooms.
  function recoveryMenu(row, info, reload) {
    const replace = (question) => ({ label: "Replace room", confirm: question, run: (btn) => roomAction("/widget/api/replace_room", info.room_id, null, btn, reload) });
    if (row.kind === "profile" && info.status === "not_created") {
      return moreMenu([{ label: "Link a room", run: (btn) => rooms.pick("Link a room", "What you post in it is then published on Bluesky, and its name, topic and avatar become your profile's. You and the bot have to be in it.")
        .then((room) => room && confirmDialog({ title: "Make " + (room.name || "this room") + " your Profile Room?", button: "Make it my Profile Room", points: [
          "Everything you post there from then on is published publicly on Bluesky.",
          "Its name, topic and avatar become your Bluesky profile's.",
        ] }).then((yes) => { if (yes) roomAction("/widget/api/link_profile", room.room_id, null, btn, () => loadContext().then(reload)); })) }], row.label + " actions");
    }
    if (row.kind === "space" && info.room_id) return moreMenu([replaceSpace("/widget/api/replace_space", {}, reload)], row.label + " actions");
    if (info.status !== "open") return null;
    if (row.kind === "profile") {
      return moreMenu([
        replace(REPLACE_ROOM),
        { label: "Unlink profile", danger: true, confirm: unlinkProfile(info.identity), run: (btn) => roomAction("/widget/api/unlink_profile", info.room_id, null, btn, () => loadContext().then(reload)) },
        { label: "Delete profile", danger: true, confirm: deleteProfile(info.identity), run: (btn) => roomAction("/widget/api/delete_profile", info.room_id, null, btn, reload) },
      ], row.label + " actions");
    }
    if (row.kind === "notifications") return moreMenu([replace(REPLACE_NOTIFICATIONS)], row.label + " actions");
    return null;
  }

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself. Each one's … menu has advanced options for managing it." }),
      list,
    ]));

    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        _RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { class: "meta" }, [
            el("div", { class: "name", text: row.label }),
            info.identity ? el("div", { class: "note", text: "For " + info.identity }) : null,
            info.room_id ? el("div", { class: "mono muted", text: info.room_id }) : null,
          ]);
          let actionBtn;
          if (info.status === "open") {
            actionBtn = linkButton("Open", matrixToUrl(info.room_id, null));
          } else if (info.status === "not_created") {
            actionBtn = plainButton("Not Created");
            actionBtn.disabled = true;
          } else {
            actionBtn = plainButton("Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind } })
                .then(() => { toast("Invited, check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          list.appendChild(el("div", { class: "list-item" }, [meta, small(actionBtn), recoveryMenu(row, info, load)]));
        });
      }).catch(() => {
        list.innerHTML = "";
        list.appendChild(el("div", { class: "muted", text: "Couldn't load." }));
      });
    }
    load();
  }

  // -- Settings ---------------------------------------------------------------

  function renderSettingsTab(app) {
    if (!ctx.has_profile) { renderSourcesCard(app); return; } // only what's for anyone browsing
    app.appendChild(pillTabs([
      { label: "General", icon: "settings", active: settingsSubTab === "general", onclick: () => { settingsSubTab = "general"; render(); } },
      { label: "Notifications", icon: "notifications", active: settingsSubTab === "notifications", onclick: () => { settingsSubTab = "notifications"; render(); } },
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as "set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your notifications room. The same settings as \"" + (ctx.command_prefix || "]") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "section" }, [el("h2", { text: "Posting" })]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/general_settings", 1, "Couldn't load your settings.");
  }

  // One toggle per preference, below the card's first ``keep`` nodes.
  function renderToggles(card, path, keep, failed) {
    function clear() { while (card.childNodes.length > keep) card.removeChild(card.lastChild); }
    function load() {
      api(path).then((data) => {
        clear();
        for (const s of data.settings) {
          card.appendChild(toggleRow(s.label, s.description, s.value, (on, input) => {
            input.disabled = true;
            api(path, { method: "POST", body: { key: s.key, value: on } })
              .then(() => toast("Done.", true))
              .catch((err) => { toast(err.message, false); input.checked = !on; })
              .finally(() => { input.disabled = false; });
          }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderSourcesCard(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Where posts come from" }),
      toggleRow("Load straight from Bluesky", "Faster, and Bluesky's public API sees your IP address. Off, " + (outsider ? "posts aren't shown." : "this bridge's server loads posts for you."),
        permission.choice(SOURCES) === true, (on) => permission.choose(SOURCES, on)),
    ]));
  }

  function renderGeneralSettings(app) {
    renderSourcesCard(app);
    renderPreferencesCard(app);
    renderRoomRecoveryCard(app);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Follows" }),
      el("div", { class: "sub", text: "Bring over who you follow from another Bluesky account, or from a file." }),
      el("div", { class: "row" }, [
        plainButton("Following list", openFollowingList),
        plainButton("Import follows", openImportFollowsModal),
      ]),
    ]));
  }

  // What is about a room, in one the user chooses: everything else is the
  // same wherever the widget is opened.
  const rooms = roomChooser({ api: api });

  // What is about a room runs in it: the bot answers there.
  function roomAction(path, roomId, body, btn, after) {
    if (btn) btn.disabled = true;
    return api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) })
      .then(() => { toast("Done. The bot's answer is in that room.", true); if (after) after(); })
      .catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }
  function backfillItems(roomId) {
    return [
      { label: "Backfill latest " + ctx.backfill_default_count + " posts", run: (btn) => roomAction("/widget/api/backfill", roomId, null, btn) },
      ctx.is_admin ? { label: "Backfill custom amount…", run: (btn) => askNumber("Backfill", "Number of posts").then((n) => { if (n) roomAction("/widget/api/backfill", roomId, { count: n }, btn); }) } : null,
    ];
  }
  // A space has no timeline for the bot to ask in, so this asks here.
  function replaceSpace(path, body, after) {
    return { label: "Replace space", confirm: { title: "Replace this space?", button: "Replace space", points: [
      "A new space is made, and every room in this one is moved into it, in the same order.",
      "This space is emptied and marked as replaced. The rooms themselves don't change.",
      "You're invited to the new space: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new space.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  // What each of these does, said before it is done (see confirmDialog).
  const ASKS_IN_ROOM = "The bot then asks you to confirm in the room. Nothing happens until you do.";
  const REPLACE_ROOM = { title: "Replace this room?", button: "Replace room", danger: true, text: "A new room takes this one's place. Nothing changes on Bluesky.", points: [
    "A new room is made for the same purpose, set up the way the bridge sets rooms up now, and linked to this one.",
    "This room is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Nobody is removed from it, and its history stays.",
    "For a Profile Room or an account's room, the other people of this server in it are invited to the new one too.",
    "A Profile Room shared with another bridge can't be replaced: that bridge would be left in the old one.",
    ASKS_IN_ROOM,
  ] };
  const REPLACE_NOTIFICATIONS = { title: "Replace your notifications room?", button: "Replace room", danger: true, points: [
    "A new notifications room is made, and the bot's notifications go there from then on.",
    "This one is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Its history stays.",
    ASKS_IN_ROOM,
  ] };
  function unlinkProfile(who) {
    return { title: "Unlink " + (who || "this identity") + " from its Profile Room?", button: "Unlink", danger: true, points: [
      "Nothing posted in the room is published any more.",
      "Anyone with enough power in the room could then make it a different identity's Profile Room.",
      "Nothing is told to Bluesky or deleted: the handle, DID, posts, follows and followers all stay. You can link the identity to a room again later.",
      "Posts already made are still built from the room's messages, so keep the bot in it.",
      ASKS_IN_ROOM,
    ] };
  }
  function deleteProfile(who) {
    return { title: "Delete " + (who || "this identity") + "?", button: "Delete identity", danger: true, text: "This can't be undone.", points: [
      "Bluesky is told the account is deleted: the profile and every post disappear there, and the DID is retired for good.",
      "Its signing key, follows and all record of its posts are erased here, and the handle is freed.",
      "You're removed from the other rooms the bridge put you in (followed accounts, chats, notifications) and from your space.",
      "The Profile Room stays, renamed to end in \"(Deleted)\", for you to leave when you like.",
      "The bot lists all of this in the room and asks you to confirm there. Nothing happens until you do.",
    ] };
  }

  // -- Admin -----------------------------------------------------------------

  function renderAdminTab(app) {
    const tab = (id, label, iconName) => ({ label: label, icon: iconName, active: adminSubTab === id, onclick: () => { adminSubTab = id; render(); } });
    app.appendChild(pillTabs([
      tab("access", "Access", "key"), tab("identities", "Identities", "user-profile"), tab("rooms", "Rooms", "room"), tab("settings", "Settings", "settings"),
    ]));
    if (adminSubTab === "identities") renderAdminIdentitiesSubTab(app);
    else if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminAccessSubTab(app);
  }

  // Grants, as "]allow", "]disallow" and "]allowed". Every grant here is
  // full; a ban outranks the user's homeserver's grant.
  function renderAdminAccessSubTab(app) {
    const RULE_TYPES = ["mxid", "homeserver"];
    const typeSelect = dropdown(RULE_TYPES, "mxid", null, "Rule type");
    // Which domain a grant puts new identities on: only shown when the
    // bridge has more than one; "" keeps a grant's stored domain.
    const domainSelect = dropdown([{ value: "", label: "Domain: keep" }], "", null, "Domain");
    domainSelect.classList.add("hidden");
    const valueInput = el("input", { type: "text", placeholder: "@user:example.org or example.org" });
    const statusLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function grantAction(path, body, btn) {
      return doAction(path, body, btn).then(loadGrants);
    }
    function loadGrants() {
      api("/widget/api/admin/grants").then((data) => {
        statusLine.textContent = "Third-party access is currently " + (data.third_party_access ? "ON" : "OFF") + ".";
        const hasDomains = (data.domains || []).length > 1;
        if (hasDomains) domainSelect.setOptions([{ value: "", label: "Domain: keep" }].concat(data.domains.map((d) => ({ value: d, label: d }))));
        domainSelect.classList.toggle("hidden", !hasDomains);
        list.innerHTML = "";
        if (!data.grants.length) { list.appendChild(el("div", { class: "muted", text: "No grants yet." })); return; }
        data.grants.forEach((g) => {
          const who = { rule_type: g.rule_type, value: g.value };
          const banned = g.tier === "banned";
          let button;
          if (banned) button = plainButton("Unban", (e) => grantAction("/widget/api/admin/allow", who, e.currentTarget));
          else if (g.rule_type === "mxid") button = dangerButton("Ban", (e) => grantAction("/widget/api/admin/disallow", who, e.currentTarget));
          else button = dangerButton("Revoke", (e) => grantAction("/widget/api/admin/disallow", who, e.currentTarget));
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: g.rule_type + ": " + g.value }),
              el("div", { class: "note", title: fullDateTime(g.granted_at), text: "tier: " + g.tier + (g.domain ? " · on " + g.domain : "") +
                " · granted by " + g.granted_by + (g.granted_at ? " · " + timeAgo(g.granted_at) : "") }),
            ]),
            small(button),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Third-party access" }),
      el("div", { class: "sub", text: "Let a user or a whole homeserver use this bridge like a user of this server. A homeserver grant asks you to reply \"confirm\" in your notifications room first. Banning a user outranks their homeserver's grant." }),
      statusLine,
      el("div", { class: "row" }, [typeSelect, domainSelect]),
      el("div", { class: "row" }, [
        valueInput,
        primaryButton("Grant", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim() };
          if (domainSelect.value) body.domain = domainSelect.value;
          grantAction("/widget/api/admin/allow", body, e.target).then(() => { valueInput.value = ""; });
        }),
        // Acts on what is typed, so a user can be banned before they have a grant of their own.
        dangerButton("Disallow", (e) => {
          if (!valueInput.value.trim()) return;
          grantAction("/widget/api/admin/disallow", { rule_type: typeSelect.value, value: valueInput.value.trim() }, e.target)
            .then(() => { valueInput.value = ""; });
        }),
      ]),
      list,
    ]));
    loadGrants();
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by handle, owner, DID…" });
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const filtered = allItems.filter((it) => {
        if (!q) return true;
        return (it.handle + " " + it.owner_matrix_id + " " + it.did + " " + (it.room_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " identities.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching identities." }));
        return;
      }
      filtered.forEach((it) => {
        const badges = [badge("profile", true)];
        if (!it.registered) badges.push(badge("not registered"));
        if (!it.active) badges.push(badge("inactive"));
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, badges.concat([el("span", { text: "@" + it.handle })])),
            el("div", { class: "note", text: "owner: " + it.owner_matrix_id + " · " + it.did + (it.room_id ? " · room: " + it.room_id : " · no Profile Room") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Identities" }),
      el("div", { class: "sub", text: "Every Bluesky account this bridge hosts." }),
      el("div", { class: "row" }, [filterInput]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/identities").then((data) => {
      allItems = data.identities;
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // An admin's actions on one of the bridge's rooms. Those the bot answers
  // in the room need them in it: "Invite me" gets them there.
  function adminRoomMenu(it) {
    const id = it.room_id;
    const replace = { label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", id, null, btn) };
    let items = [];
    if (it.kind === "Profile") {
      items = [replace];
      if (it.owner_matrix_id === ctx.matrix_user_id) {
        items.push({ label: "Unlink profile", danger: true, confirm: unlinkProfile("@" + it.maps_to), run: (btn) => roomAction("/widget/api/unlink_profile", id, null, btn) });
        items.push({ label: "Delete profile", danger: true, confirm: deleteProfile("@" + it.maps_to), run: (btn) => roomAction("/widget/api/delete_profile", id, null, btn) });
      }
    } else if (it.kind === "Remote User") items = backfillItems(id).concat([replace]);
    else if (it.kind === "Notifications") items = [Object.assign({}, replace, { confirm: REPLACE_NOTIFICATIONS })];
    else if (it.kind === "Chat") items = [replace];
    else if (it.kind === "Space" && it.owner_matrix_id) items = [replaceSpace("/widget/api/admin/replace_space", { user: it.owner_matrix_id })];
    return moreMenu([{ label: "Invite me", run: (btn) => {
      btn.disabled = true;
      api("/widget/api/admin/room_invite", { method: "POST", body: { room: id } })
        .then(() => toast("Invited, check your invites.", true))
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } }].concat(items), "Room actions");
  }

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = dropdown([{ value: "all", label: "All kinds" }], "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.room_id + " " + it.kind + " " + it.maps_to + " " + (it.owner_matrix_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " rooms.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching rooms." }));
        return;
      }
      filtered.forEach((it) => {
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [badge(it.kind, true), el("span", { text: it.room_id })]),
            el("div", { class: "note", text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "shared, no single owner") }),
          ]),
          adminRoomMenu(it),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Backstage space" }),
      el("div", { class: "sub", text: "A single shared space every ghost joins once, so Remote User Rooms and Profile Rooms can let them join without an invite every time. Never used for chat or notifications rooms." }),
      backstageBody,
    ]));

    api("/widget/api/admin/backstage_space").then((data) => {
      backstageBody.innerHTML = "";
      if (!data.enabled) {
        backstageBody.appendChild(el("div", { class: "muted", text: "Disabled (bridge.backstage_space_enabled is off)." + (data.room_id ? " Room ID from before it was disabled: " + data.room_id : "") }));
        return;
      }
      backstageBody.appendChild(el("div", { class: "row" }, [
        el("span", { class: "mono grow", text: data.room_id || "(not created yet)" }),
        plainButton("Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge manages, and what it stands for on Bluesky." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kindSelect.setOptions([{ value: "all", label: "All kinds" }].concat(kinds));
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by key, label, description…" });
    const sectionSelect = dropdown([{ value: "all", label: "All sections" }], "all", () => renderList(), "Section");
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "source-notice hidden" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "row note" }, [icon("lock"), el("span", { text: "Set in config.yaml, not shown here." })]);
      }
      if (item.type === "bool") return toggleRow("", "", item.value, null, !item.editable);
      if (item.type === "enum") {
        const choice = dropdown(item.enum_choices || [], item.value, null, item.label);
        choice.disabled = !item.editable;
        return choice;
      }
      if (item.type === "list_str") {
        return el("textarea", { rows: "3", disabled: item.editable ? null : "disabled", text: (item.value || []).join("\n") });
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.input.checked;
      if (item.type === "int") {
        const n = parseInt(control.value, 10);
        if (Number.isNaN(n)) throw new Error("Enter a whole number.");
        return n;
      }
      if (item.type === "float") {
        const n = parseFloat(control.value);
        if (Number.isNaN(n)) throw new Error("Enter a number.");
        return n;
      }
      if (item.type === "list_str") {
        return control.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
      }
      return control.value;
    }

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const section = sectionSelect.value;
      const filtered = allItems.filter((it) => {
        if (section !== "all" && it.section !== section) return false;
        if (!q) return true;
        return (it.key + " " + it.label + " " + it.description).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " settings.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching settings." }));
        return;
      }
      filtered.forEach((it) => {
        const control = valueControl(it);
        const badges = [badge(it.section, true), badge(
          it.sensitive ? "secret" : !it.editable ? "config.yaml only" : it.source === "database" ? "database override" : "config.yaml")];

        const actions = [];
        if (it.editable) {
          actions.push(small(primaryButton("Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.currentTarget).then(loadSettings);
          })));
          if (it.source === "database") {
            actions.push(small(plainButton("Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.currentTarget).then(loadSettings))));
          }
        }

        list.appendChild(el("div", { class: "list-item stack" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [el("span", { text: it.label })].concat(badges)),
            el("div", { class: "mono muted", text: it.key }),
            el("div", { class: "note", text: it.description }),
            el("div", { class: "value" }, [control]),
          ]),
          el("div", { class: "actions" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.classList.toggle("hidden", !!data.overrides_enabled);
        banner.textContent = data.overrides_enabled ? "" :
          "Database setting overrides are disabled for this deployment (bridge.allow_db_setting_overrides: false). Every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.setOptions([{ value: "all", label: "All sections" }].concat(sections));
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  async function loadContext() {
    const first = !ctx;
    ctx = bridge.absent ? localContext() : await api("/widget/api/context");
    contextKnown();
    rememberHints();
    loadIdentityState();
    // Home is drawn already: leave its feed and search box alone.
    if (first && homeState && currentTab === "home" && !profileView && !threadView && !createIdentityView) { renderSidebar(); refreshHomeMenu(); }
    else render();
  }

  let startGeneration = 0;
  let connectError = "";
  let connecting = null;

  function failConnecting(message) {
    startGeneration++;
    connectError = message;
    if (signIn) signIn.fail(new Error(message));
    render();
  }

  function renderConnectError(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: connectError }),
      el("div", { class: "row" }, [primaryButton("Retry", () => start())]),
    ]));
  }

  // "Connecting…", in place of whatever needs the sign-in.
  function connectingNode() {
    if (!connecting) {
      const cancelBtn = plainButton("Cancel", () => failConnecting("Cancelled."));
      cancelBtn.classList.add("hidden");
      connecting = el("div", { class: "spinner" }, [el("div", { text: "Connecting…" }), cancelBtn]);
      setTimeout(() => { cancelBtn.classList.remove("hidden"); }, 3000);
    }
    return connecting;
  }

  async function start() {
    const myGeneration = ++startGeneration;
    sessionId = null;
    homeState = null;
    connecting = null;
    connectError = "";
    signIn = {};
    signIn.done = new Promise((resolve, reject) => { signIn.ok = resolve; signIn.fail = reject; });
    signIn.done.catch(() => {});
    render();
    try {
      bridge.restart = start; // the Sign In button starts again
      await findBridge(params);
      if (myGeneration !== startGeneration) return;
      if (!bridge.absent) {
        const creds = await getOpenIdToken();
        if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
        const session = await api("/widget/api/session", {
          method: "POST",
          body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
        });
        if (myGeneration !== startGeneration) return;
        if (!tooOld(session) && acceptSession(session)) { sessionId = session.session_id; outsider = !!session.outsider; }
      }
      if (bridge.absent) outsider = true;
      signIn.ok();
      if (refreshHome) refreshHome();
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      failConnecting(e.message);
    }
  }

  let collapsedBefore = false;
  try { collapsedBefore = localStorage.getItem("bluesky-bridge-sidebar-collapsed") === "1"; } catch (e) {}
  initSidebar("bluesky-bridge-sidebar-width", collapsedBefore);
  initFloatingButtons(() => { mobileMenuOpen = true; render(); });

  start();
})();
</script>
</body>
</html>
""").replace("/*DIRECT_JS*/", _DIRECT_FILE.read_text(encoding="utf-8")).replace("/*HLS_VERSION*/", _HLS_VERSION),
             nav=[("public", "Home"), ("user-profile-solid", "Profile"), ("settings", "Settings")])

# What a bundled copy's loader gets the current page from (config.json "live").
add_bundle_routes(router, _PAGE)
