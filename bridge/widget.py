"""A Matrix room widget for the bridge: buttons for what ``]follow``,
``]block``, ``]replace room`` and the rest do as commands, as a small web
page any widget-capable client can show in a room. Modelled on
matrix-appservice-activitypub's.

Nothing the page's URL says is trusted (a client fills in
``$matrix_user_id``/``$matrix_room_id``, but anyone can write a URL). The
page instead asks its client for a Matrix OpenID token, which the
homeserver itself vouches for (``SynapseClient.verify_openid_token``), and
gets a short-lived session for that user. Every ``/widget/api/*`` action
needs that session (``Authorization: Bearer <session>``), and works only in
a room the user is joined to.

Each action runs the same ``bridge.commands`` handler the command does --
same checks, and the same notice in the room as its answer. The page only
shows state and triggers those; it holds no bridge logic of its own.
"""

from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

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
from bridge.commands import (
    _block_rkey,
    _handle_backfill,
    _handle_banner,
    _handle_block,
    _handle_chat,
    _handle_create_profile,
    _handle_follow,
    _handle_import_follows,
    _handle_unfollow,
    bot_mxid,
    notice,
    parse_follows_list,
    run_follows_import,
)
from bridge.follows import invite_to_room, run_in_background
from bridge.post_mirroring import import_post
from bridge.profile_sync import sync_profile_record
from bridge.spaces import add_room_to_space
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

router = APIRouter()

# -- sessions -----------------------------------------------------------------
#
# In memory only: after a restart an open widget just signs in again on its
# next action, which the page does without the user noticing, and a leaked
# session is useless once the process it was made by is gone.
_SESSION_TTL_SECONDS = 3600
_sessions: dict[str, tuple[str, float]] = {}  # session -> (matrix_user_id, expires_at)


def _new_session(matrix_user_id: str) -> str:
    now = time.monotonic()
    for session_id, (_user, expires_at) in list(_sessions.items()):
        if expires_at < now:
            del _sessions[session_id]
    session_id = secrets.token_urlsafe(32)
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
    return entry[0]


async def _room_member(request: Request, room_id: str) -> str:
    """The session's user, provided they are joined to ``room_id``."""
    user = _session_user(request)
    try:
        member = await request.app.state.synapse.get_room_state(
            room_id, "m.room.member", user, as_user_id=bot_mxid(request.app.state.config)
        )
    except SynapseError:
        member = None
    if (member or {}).get("membership") != "join":
        raise HTTPException(403, "You need to be in this room to use the widget here.")
    return user


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("room_id"), str):
        raise HTTPException(400, "room_id is required")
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
    if server_name != config.synapse.server_name:
        raise HTTPException(403, f"This widget only works for accounts on {config.synapse.server_name}.")
    user = await request.app.state.synapse.verify_openid_token(access_token)
    if user is None or user.split(":", 1)[-1] != config.synapse.server_name:
        raise HTTPException(403, "Could not verify who you are with the homeserver.")
    return JSONResponse({"session_id": _new_session(user), "matrix_user_id": user})


# -- what the page shows ----------------------------------------------------------


async def _display_name(request: Request, user_id: str) -> str | None:
    try:
        return (await request.app.state.synapse.get_profile(user_id)).get("displayname")
    except SynapseError:
        return None


@router.get("/widget/api/context")
async def widget_context(request: Request, room_id: str) -> JSONResponse:
    user = await _room_member(request, room_id)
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

    return JSONResponse(
        {
            "matrix_user_id": user,
            "is_admin": await is_admin(app, user),
            "has_profile": own is not None,
            "has_profile_room": own is not None and bool(own.profile_room_id),
            "own_handle": app.state.pds.handle_of(own) if own is not None else None,
            "domain": config.bridge.domain,
            "backfill_default_count": config.atproto.follow_backfill_count,
            "command_prefix": config.appservice.command_prefix,
            "room": room,
        },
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
# its context afterwards, and the handler's notice in the room says what
# happened, exactly as if the command had been typed.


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
    return await _dispatch(request, body["room_id"], _handle_follow, argument=_handle_argument(body))


@router.post("/widget/api/unfollow")
async def widget_unfollow(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, body["room_id"], _handle_unfollow, argument=_handle_argument(body))


@router.post("/widget/api/block")
async def widget_block(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, body["room_id"], _handle_block, argument=_handle_argument(body), block=True)


@router.post("/widget/api/unblock")
async def widget_unblock(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, body["room_id"], _handle_block, argument=_handle_argument(body), block=False)


@router.post("/widget/api/chat")
async def widget_chat(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, body["room_id"], _handle_chat, argument=_handle_argument(body))


@router.post("/widget/api/import")
async def widget_import(request: Request) -> JSONResponse:
    """Bring one post into Matrix (a bsky.app link or at:// URI), invite the
    user to its room, and say where it is, so the page can link to it."""
    # Imported here: bridge.widget_browse builds on this module.
    from bridge.widget_browse import resolve_post_reference

    body = await _json(request)
    user = await _room_member(request, body["room_id"])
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
    return await _dispatch(request, body["room_id"], _handle_import_follows, argument=_handle_argument(body), content={})


@router.post("/widget/api/import_follows")
async def widget_import_follows(request: Request, room_id: str) -> JSONResponse:
    """Like replying ``import follows`` to an uploaded file, but the page
    hands over the file itself."""
    user = await _room_member(request, room_id)
    own = await request.app.state.repository.get_account_for_user(user)
    if own is None:
        raise HTTPException(400, "You need a Bluesky identity before importing follows.")
    references = parse_follows_list((await request.body()).decode("utf-8", errors="replace"))
    if not references:
        raise HTTPException(
            400, "That file doesn't list any Bluesky accounts -- expected one handle, DID or bsky.app profile link per line."
        )
    await notice(
        request, room_id,
        f"Importing {len(references)} follows -- this can take a while (each new account gets its own room). "
        "I'll post a summary here when it's done.",
    )
    run_in_background(request.app, run_follows_import(request, account=own, room_id=room_id, references=references))
    return JSONResponse({"ok": True, "count": len(references)})


@router.post("/widget/api/backfill")
async def widget_backfill(request: Request) -> JSONResponse:
    body = await _json(request)
    count = body.get("count")
    argument = str(int(count)) if isinstance(count, (int, float)) and count else ""
    return await _dispatch(request, body["room_id"], _handle_backfill, argument=argument, content={})


@router.post("/widget/api/create_profile")
async def widget_create_profile(request: Request) -> JSONResponse:
    body = await _json(request)
    return await _dispatch(request, body["room_id"], _handle_create_profile)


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


# -- admin --------------------------------------------------------------------------------
#
# Every route re-checks that the session's user is a bridge admin.


async def _admin(request: Request) -> str:
    user = _session_user(request)
    if not await is_admin(request.app, user):
        raise HTTPException(403, "Only a bridge admin can do this.")
    return user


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


@router.get("/widget")
async def widget_page() -> HTMLResponse:
    # no-store: otherwise a client's webview may keep showing an old
    # version of the page after the bridge is updated.
    return HTMLResponse(_WIDGET_HTML, headers={"Cache-Control": "no-store, must-revalidate"})


_WIDGET_HTML = r"""<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bluesky Bridge</title>
<link rel="icon" href="/widget/icon">
<style>
  :root {
    --bg: #ffffff; --card: #ffffff; --border: #e1e6ec;
    --text: #1b1d22; --muted: #656d77; --muted2: #818a95;
    --accent: #1083fe; --accent-text: #ffffff; --hover: #f0f2f5;
    --danger: #dc2626; --danger-bg: #fef2f2; --ok-bg: #f0fdf4; --ok-text: #15803d;
    --radius-card: 12px; --radius-inner: 8px; --radius-chip: 6px;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #101317; --card: #101317; --border: #26282d; --text: #ebeef2;
      --muted: #808994; --muted2: #656c76; --accent: #4ea1ff; --accent-text: #0b0f14;
      --hover: #1d1f24; --danger: #f87171; --danger-bg: #2a1618; --ok-bg: #12241a; --ok-text: #4ade80;
    }
  }
  :root[data-theme="dark"] {
    --bg: #101317; --card: #101317; --border: #26282d; --text: #ebeef2;
    --muted: #808994; --muted2: #656c76; --accent: #4ea1ff; --accent-text: #0b0f14;
    --hover: #1d1f24; --danger: #f87171; --danger-bg: #2a1618; --ok-bg: #12241a; --ok-text: #4ade80;
  }
  :root[data-theme="light"] {
    --bg: #ffffff; --card: #ffffff; --border: #e1e6ec; --text: #1b1d22;
    --muted: #656d77; --muted2: #818a95; --accent: #1083fe; --accent-text: #ffffff;
    --hover: #f0f2f5; --danger: #dc2626; --danger-bg: #fef2f2; --ok-bg: #f0fdf4; --ok-text: #15803d;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font: 16px/1.5 Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    min-height: 100vh;
  }
  #content { padding: 16px; }
  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius-card);
    padding: 16px; margin-bottom: 12px;
  }
  h1 { font-size: 15px; margin: 0 0 4px; display: flex; align-items: center; gap: 8px; }
  h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .04em; color: var(--muted); margin: 0 0 10px; }
  .sub { color: var(--muted); font-size: 13px; margin: 0 0 12px; word-break: break-word; }
  .badge {
    display: inline-block; font-size: 11px; padding: 2px 8px; border-radius: 999px;
    background: var(--accent); color: var(--accent-text); font-weight: 600;
  }
  .row { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; align-items: center; }
  .row:last-child { margin-bottom: 0; }
  button {
    font: inherit; font-size: 13px; font-weight: 600; border: 1px solid var(--border); background: var(--card);
    color: var(--text); border-radius: var(--radius-inner); padding: 8px 14px; cursor: pointer;
  }
  button.primary { background: var(--accent); color: var(--accent-text); border-color: var(--accent); }
  button.danger { color: var(--danger); border-color: var(--danger); }
  button:disabled { opacity: .5; cursor: default; }
  button:not(:disabled):hover { background: var(--hover); }
  button.primary:not(:disabled):hover { filter: brightness(1.08); background: var(--accent); }
  button:not(:disabled):active { transform: translateY(1px); }
  input[type=text], input[type=number], input[type=password], select {
    font: inherit; font-size: 13px; border: 1px solid var(--border); background: var(--bg); color: var(--text);
    border-radius: var(--radius-inner); padding: 8px 10px; flex: 1; min-width: 120px;
  }
  .toast {
    position: fixed; left: 16px; right: 16px; bottom: 16px; padding: 10px 14px; border-radius: var(--radius-inner);
    font-size: 13px; font-weight: 600; display: none; z-index: 60;
  }
  .toast.ok { background: var(--ok-bg); color: var(--ok-text); display: block; }
  .toast.err { background: var(--danger-bg); color: var(--danger); display: block; }
  .kv { display: flex; justify-content: space-between; font-size: 13px; padding: 4px 0; gap: 12px; }
  .kv span:first-child { color: var(--muted); }
  .list { display: flex; flex-direction: column; gap: 6px; }
  .list-item {
    display: flex; justify-content: space-between; align-items: center; padding: 8px 10px;
    border: 1px solid var(--border); border-radius: var(--radius-inner); font-size: 13px; gap: 10px;
  }
  .list-item.clickable { cursor: pointer; }
  .list-item.clickable:hover { background: var(--hover); }
  .checkbox-label { display: flex; align-items: center; gap: 6px; font-size: 13px; cursor: pointer; }
  .muted { color: var(--muted); }
  .spinner { text-align: center; color: var(--muted); padding: 40px 0; }
  .confirm-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 6px; }
  .confirm-row .muted { font-size: 13px; }
  a { color: var(--accent); }
  .toggle-on { background: var(--ok-bg); color: var(--ok-text); border-color: var(--ok-bg); }

    #shell { display: flex; min-height: 100vh; align-items: stretch; }
  #sidebar {
    display: flex; flex-direction: column; gap: 2px; padding: 12px 8px; width: 176px; flex-shrink: 0;
    border-right: 1px solid var(--border); background: var(--card);
    position: sticky; top: 0; align-self: flex-start; height: 100vh; overflow-y: auto;
    transition: width .15s ease;
  }
  #shell.collapsed #sidebar { width: 56px; }
  .nav-item {
    display: flex; align-items: center; gap: 10px; font: inherit; font-size: 13px; font-weight: 600;
    color: var(--muted); background: none; border: none; border-radius: var(--radius-inner);
    padding: 10px; cursor: pointer; white-space: nowrap; text-align: left; width: 100%; overflow: hidden;
  }
  .nav-item:hover { background: var(--hover); color: var(--text); }
  .nav-item.active { background: var(--hover); color: var(--accent); }
  .nav-item .icon { flex-shrink: 0; width: 20px; height: 20px; display: flex; align-items: center; justify-content: center; font-size: 16px; }
  .nav-item .label { overflow: hidden; text-overflow: ellipsis; }
  #shell.collapsed .nav-item .label { display: none; }
  #shell.collapsed .nav-item { justify-content: center; }

    .mobile-menu-btn {
    display: none; position: fixed; top: 12px; left: 12px; width: 34px; height: 34px; border-radius: 50%;
    border: 1px solid var(--border); background: var(--card); color: var(--text); font-size: 15px;
    align-items: center; justify-content: center; cursor: pointer;
    box-shadow: 0 2px 8px rgba(0,0,0,.15); z-index: 40;
  }
  .mobile-menu-btn:hover { background: var(--hover); }
  @media (max-width: 720px) {
    #sidebar { display: none; }
    #shell.mobile-menu-open #sidebar {
      display: flex; position: fixed; inset: 0; z-index: 50; width: 100%; height: 100vh; padding: 16px 12px;
    }
    #shell.mobile-menu-open .nav-item { justify-content: flex-start; padding: 14px 12px; font-size: 15px; }
    #shell.mobile-menu-open .nav-item .label { display: inline; }
    #shell.mobile-menu-open #sidebar-toggle { display: none; }
    #shell.mobile-menu-open #content { display: none; }
    .mobile-menu-btn { display: flex; }
            body #content { padding-top: 56px; }
  }
    #content { padding: 16px; flex: 1; min-width: 0; max-width: 700px; }
  .placeholder { text-align: center; color: var(--muted); padding: 48px 16px; font-size: 13px; }
    .browse-source-notice { padding: 16px; border-bottom: 1px solid var(--border); }

    .post-card { display: flex; gap: 12px; padding: 16px; position: relative; }
  .post-card + .post-card { border-top: 1px solid var(--border); }
  .avatar { width: 40px; height: 40px; border-radius: 50%; flex-shrink: 0; background: var(--hover); object-fit: cover; }
  .avatar.sm { width: 24px; height: 24px; }
  .avatar-fallback {
    display: flex; align-items: center; justify-content: center; background: var(--accent); color: var(--accent-text);
    font-weight: 700; font-size: 1.1em;
  }
  .post-body { flex: 1; min-width: 0; }
  .post-header { display: flex; align-items: baseline; gap: 6px; font-size: 14px; }
  .post-header-left { display: flex; align-items: baseline; gap: 6px; min-width: 0; overflow: hidden; }
  .post-header-right { margin-left: auto; flex-shrink: 0; display: flex; align-items: center; gap: 2px; }
  .post-header .name { font-weight: 600; color: var(--text); }
  .post-header .handle, .post-header .time { color: var(--muted); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .post-header .time { text-decoration: none; }
  .post-header .time:hover { text-decoration: underline; }
  .view-icon-btn { border: none; background: none; color: var(--muted); font-size: 13px; padding: 0 0 0 4px; cursor: pointer; flex-shrink: 0; line-height: 1; }
  .view-icon-btn:hover { color: var(--text); }
  .post-timestamp-full { font-size: 12px; color: var(--muted); margin: 6px 0; }
  .boosted-by { font-size: 12px; color: var(--muted); margin-bottom: 4px; }
  .boosted-by img.emoji, .post-header .name img.emoji { width: 1em; height: 1em; }
  .reply-to-line { font-size: 12px; color: var(--muted); margin-bottom: 4px; cursor: pointer; }
    .post-card.chain-link + .post-card { border-top: none; }
  .post-card.chain-link::after {
    content: ""; position: absolute; left: 35px; top: 56px; bottom: -17px; width: 2px; background: var(--border);
  }
  .reply-to-line:hover { color: var(--accent); }
  .post-content { font-size: 16px; line-height: 1.5; margin: 4px 0; overflow-wrap: break-word; }
  .post-content p { margin: 0 0 8px; }
  .post-content p:last-child { margin-bottom: 0; }
  .post-content a { color: var(--accent); }
  img.emoji { width: 1.2em; height: 1.2em; vertical-align: -0.2em; object-fit: contain; }
  .post-media { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; margin: 8px 0; border-radius: var(--radius-inner); overflow: hidden; }
  .post-media img, .post-media video { width: 100%; max-height: 360px; object-fit: cover; display: block; background: var(--hover); }
  .post-media-audio { width: 100%; grid-column: 1 / -1; }
    .post-media.single { grid-template-columns: 1fr; }
  .post-media.single img, .post-media.single video { max-height: 560px; object-fit: contain; }
  .post-counts { display: flex; gap: 14px; margin-top: 8px; font-size: 13px; color: var(--muted); }
  .post-counts .count-item { display: flex; align-items: center; gap: 4px; }
  .post-reactions { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
  .reaction-chip {
    display: inline-flex; align-items: center; gap: 3px; background: var(--hover); border-radius: var(--radius-chip);
    padding: 2px 6px; font-size: 12px; color: var(--muted);
  }
  .reaction-chip img.emoji { width: 14px; height: 14px; }
  .post-actions { display: flex; gap: 4px; margin-top: 8px; }
  .post-actions button, .post-actions a {
    border: none; background: none; padding: 6px 8px; font-size: 12px; color: var(--muted);
    display: flex; align-items: center; gap: 4px; border-radius: var(--radius-chip);
    text-decoration: none; cursor: pointer;
  }
  .post-actions button:hover, .post-actions a:hover { background: var(--hover); color: var(--text); }
  .post-actions button.imported, .post-actions a.imported { color: var(--ok-text); }
  a.link-button {
    font: inherit; font-size: 13px; font-weight: 600; border: 1px solid var(--border); background: var(--card);
    color: var(--text); border-radius: var(--radius-inner); padding: 8px 14px; cursor: pointer;
    display: inline-block; text-decoration: none;
  }
  a.link-button:hover { background: var(--hover); }
  .post-card.open-thread { cursor: pointer; }
  .post-card.thread-ancestor { opacity: .8; }
  .post-card.thread-focus { background: var(--hover); border-radius: var(--radius-card); cursor: default; }
    .thread-chain { margin-bottom: 12px; }
  .skel { background: var(--border); opacity: .5; border-radius: 4px; height: 12px; }
  .skel-card { display: flex; gap: 12px; padding: 16px; }
  .skel-card + .skel-card { border-top: 1px solid var(--border); }
  .skel-lines { flex: 1; display: flex; flex-direction: column; gap: 8px; }
  .account-card { display: flex; align-items: center; gap: 10px; padding: 10px; border: 1px solid var(--border); border-radius: var(--radius-inner); }
  .account-card .meta { flex: 1; min-width: 0; }
  .account-card .name { font-weight: 600; font-size: 13px; }
  .account-card .handle { color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .scope-toggle { display: flex; gap: 2px; background: var(--hover); border-radius: var(--radius-inner); padding: 2px; }
  .scope-toggle button { border: none; background: none; }
  .scope-toggle button.active { background: var(--card); box-shadow: 0 1px 2px rgba(0,0,0,.08); }

    .identity-card {
    display: flex; align-items: center; gap: 8px; padding: 8px; margin-top: auto;
    border-radius: var(--radius-inner); cursor: pointer; position: relative; width: 100%;
    border: none; background: none; text-align: left; color: var(--text); font: inherit;
  }
  .identity-card:hover { background: var(--hover); }
  .identity-card .avatar { width: 28px; height: 28px; }
  .identity-meta { flex: 1; min-width: 0; overflow: hidden; }
  .identity-meta .name { font-weight: 600; font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .identity-meta .handle { font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #shell.collapsed .identity-meta, #shell.collapsed .identity-dropdown-btn { display: none; }
  #shell.collapsed .identity-card { justify-content: center; }
  .identity-dropdown-btn {
    border: none; background: none; color: var(--muted); padding: 4px; cursor: pointer; font-size: 12px; flex-shrink: 0;
  }
  .form-error {
    color: #e5484d; font-size: 13px; margin-top: 8px; padding: 8px 10px;
    border: 1px solid #e5484d; border-radius: var(--radius-inner); background: rgba(229,72,77,.08);
  }
  .form-textarea {
    font: inherit; font-size: 13px; border: 1px solid var(--border); background: var(--bg); color: var(--text);
    border-radius: var(--radius-inner); padding: 8px 10px; width: 100%; resize: vertical;
  }
  .file-preview {
    display: flex; align-items: center; gap: 10px; padding: 8px 10px; margin-top: 6px;
    border: 1px solid var(--border); border-radius: var(--radius-inner);
  }
  .file-preview-icon { font-size: 22px; flex-shrink: 0; }
  .file-preview-thumb-img { width: 48px; height: 27px; object-fit: cover; border-radius: var(--radius-chip); flex-shrink: 0; background: var(--hover); }
  .file-preview-meta { flex: 1; min-width: 0; }
  .file-preview-name { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .file-preview-size { font-size: 12px; }
  .file-preview-remove {
    border: none; background: none; color: var(--muted); font-size: 14px; cursor: pointer; padding: 4px; flex-shrink: 0;
  }
  .file-preview-remove:hover { color: var(--danger); }

    .modal-backdrop {
    position: fixed; inset: 0; background: rgba(0,0,0,.5); display: flex; align-items: center;
    justify-content: center; z-index: 50; padding: 16px;
  }
  .modal-backdrop .card { max-width: 480px; width: 100%; max-height: 85vh; overflow-y: auto; margin-bottom: 0; }
  .modal-close { border: none; background: none; color: var(--muted); font-size: 16px; padding: 4px 8px; cursor: pointer; }
  .modal-actions { justify-content: flex-end; }
  .clickable { cursor: pointer; }

    .back-link {
    border: none; background: none; color: var(--text); font-weight: 600; font-size: 13px;
    cursor: pointer; padding: 4px 0 12px; display: block;
  }
  .back-link:hover { color: var(--accent); background: none; }
  .profile-page { max-width: 700px; }
  .profile-banner-wrap {
    position: relative; width: 100%; height: 180px; border-radius: var(--radius-card);
    overflow: hidden; background: var(--hover); margin-bottom: 44px;
  }
  .profile-banner-empty { background: linear-gradient(135deg, var(--hover), var(--border)); }
  .profile-banner-img { width: 100%; height: 100%; object-fit: cover; display: block; }
  .banner-edit-btn {
    position: absolute; top: 10px; right: 10px; width: 32px; height: 32px; border-radius: 50%;
    border: none; background: rgba(0,0,0,.55); color: #fff; cursor: pointer; font-size: 14px;
    display: flex; align-items: center; justify-content: center; padding: 0;
  }
  .profile-header-row { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; margin-bottom: 8px; }
  .profile-avatar-xl {
    width: 88px; height: 88px; font-size: 32px; border: 4px solid var(--bg);
    margin-top: -66px; position: relative; z-index: 1; flex-shrink: 0;
  }
  .profile-stats { display: flex; flex-direction: column; align-items: flex-end; gap: 2px; padding-bottom: 8px; }
  .profile-stat { color: var(--muted); font-size: 13px; }
  .profile-name { font-size: 20px; font-weight: 700; margin: 4px 0 0; }
  .profile-handle { display: flex; align-items: center; gap: 6px; color: var(--muted); font-size: 13px; margin: 2px 0 10px; overflow-wrap: anywhere; }
  .copy-btn { border: none; background: none; color: var(--muted); cursor: pointer; padding: 2px; font-size: 12px; }
  .copy-btn:hover { color: var(--text); }
  .profile-bio { font-size: 14px; line-height: 1.5; margin-bottom: 10px; overflow-wrap: break-word; }

    .scroll-top-btn {
    position: fixed; top: 16px; right: 16px; width: 36px; height: 36px; border-radius: 50%;
    border: 1px solid var(--border); background: var(--card); color: var(--text); font: inherit; font-weight: 700;
    cursor: pointer; display: none; align-items: center; justify-content: center;
    box-shadow: 0 2px 8px rgba(0,0,0,.15); z-index: 40;
  }
  .scroll-top-btn.visible { display: flex; }
  .scroll-top-btn:hover { background: var(--hover); }
  .quote-card {
    border: 1px solid var(--border); border-radius: var(--radius-inner); padding: 10px 12px; margin: 8px 0;
  }
  .quote-card:hover { background: var(--hover); }
  .quote-card .post-content { font-size: 14px; }
  .external-card {
    display: flex; gap: 10px; border: 1px solid var(--border); border-radius: var(--radius-inner);
    overflow: hidden; margin: 8px 0; text-decoration: none; color: var(--text);
  }
  .external-card:hover { background: var(--hover); }
  .external-thumb { width: 96px; min-height: 72px; object-fit: cover; flex-shrink: 0; background: var(--hover); }
  .external-meta { padding: 8px 10px; min-width: 0; }
  .external-title { font-weight: 600; font-size: 14px; overflow: hidden; text-overflow: ellipsis; }
  .external-desc { font-size: 13px; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
  .external-host { font-size: 12px; }
  .post-media a.video-thumb { position: relative; display: block; }
  .video-play {
    position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); width: 48px; height: 48px;
    border-radius: 50%; background: rgba(0,0,0,.6); color: #fff; display: flex; align-items: center;
    justify-content: center; font-size: 20px;
  }
  .avatar-edit-wrap { position: relative; }
  .avatar-edit-btn { top: auto; right: -4px; bottom: 4px; width: 28px; height: 28px; font-size: 12px; z-index: 2; }
  optgroup { font-weight: 600; }
</style>
</head>
<body>
  <div id="shell">
    <div id="sidebar"></div>
    <div id="content"><div id="app"><div class="spinner">Connecting&hellip;</div></div></div>
  </div>
  <div id="toast" class="toast"></div>
  <button id="scroll-top-btn" class="scroll-top-btn" title="Scroll to top">^</button>
  <button id="mobile-menu-btn" class="mobile-menu-btn" title="Menu" aria-label="Menu">&#9776;</button>

<script>
(function () {
  "use strict";
  const params = new URLSearchParams(location.search);
  const widgetId = params.get("widgetId") || "";
  const roomId = params.get("matrix_room_id") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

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

  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    sessionId = session.session_id;
  }

  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    const body = opts.raw ? opts.raw : (opts.body ? JSON.stringify(opts.body) : undefined);
    const res = await fetch(path, { method: opts.method || "GET", headers, body });
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) {  }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw new Error(errorMessage(data, res.status));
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

  function toast(message, ok) {
    const el = document.getElementById("toast");
    el.textContent = message;
    el.className = "toast " + (ok ? "ok" : "err");
    clearTimeout(toast._t);
    toast._t = setTimeout(() => { el.className = "toast"; }, 4000);
  }

  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      await api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) });
      toast("Done.", true);
      await loadContext();
    } catch (e) {
      toast(e.message, false);
    } finally {
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach((k) => {
      if (k === "text") node.textContent = attrs[k];
      else if (k === "class") node.className = attrs[k];
      else if (k.indexOf("on") === 0) node.addEventListener(k.slice(2), attrs[k]);
      else node.setAttribute(k, attrs[k]);
    });
    (children || []).forEach((c) => node.appendChild(c));
    return node;
  }

  function avatarEl(url, label, extraClass, style, onclick) {
    const cls = "avatar" + (extraClass ? " " + extraClass : "");
    const initial = ((label || "").trim().charAt(0) || "?").toUpperCase();
    const attrs = { class: cls + " avatar-fallback", text: initial, style: style || "" };
    if (onclick) attrs.onclick = onclick;
    if (!url) return el("div", attrs);
    const imgAttrs = { class: cls, src: url, alt: "", style: style || "" };
    if (onclick) imgAttrs.onclick = onclick;
    const img = el("img", imgAttrs);
    img.addEventListener("error", () => { img.replaceWith(el("div", attrs)); }, { once: true });
    return img;
  }

  function nameNode(tag, cls, plain, nameHtml, onclick) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (nameHtml) node.innerHTML = nameHtml; else node.textContent = plain;
    if (onclick) node.addEventListener("click", onclick);
    return node;
  }

  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  function linkButton(icon, title, href) {
    return el("a", { class: "link-button", text: title, title: title, "aria-label": title, href: href, target: "_blank", rel: "noopener" });
  }

  let ctx = null;
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "\u{1F3E0}" },
    { id: "profile", label: "Profile", icon: "\u{1F464}" },
    { id: "settings", label: "Settings", icon: "\u{2699}\u{FE0F}" },
    { id: "admin", label: "Admin", icon: "\u{1F6E0}\u{FE0F}" },
  ];
  let currentTab = "home";
  // A profile or thread drilled into from any tab; "Back" returns to the tab.
  let profileView = null;
  let threadView = null;
  let adminSubTab = "identities";
  let settingsSubTab = "notifications";
  let sidebarCollapsed = (function () {
    try { return localStorage.getItem("bluesky-bridge-sidebar-collapsed") === "1"; } catch (e) { return false; }
  })();
  let mobileMenuOpen = false;

  // -- modal ------------------------------------------------------------------

  function openModal(contentNode) {
    closeModal();
    const backdrop = el("div", {
      id: "modal-backdrop", class: "modal-backdrop",
      onclick: (e) => { if (e.target.id === "modal-backdrop") closeModal(); },
    }, [contentNode]);
    document.body.appendChild(backdrop);
  }
  function closeModal() {
    const existing = document.getElementById("modal-backdrop");
    if (existing) existing.remove();
  }

  // -- identity (sidebar card) ----------------------------------------------------

  let identityState = { profile: null };

  async function loadIdentityState() {
    if (!ctx || !ctx.has_profile) { identityState = { profile: null }; return; }
    try {
      identityState.profile = await api("/widget/api/profile");
    } catch (e) {
      identityState.profile = { handle: ctx.own_handle, display_name: ctx.own_handle, avatar_url: null };
    }
  }

  function renderIdentityCard(bar) {
    if (!ctx) return;
    if (!ctx.has_profile) {
      bar.appendChild(el("button", {
        class: "identity-card", title: "Create your Bluesky identity",
        onclick: (e) => {
          e.stopPropagation();
          currentTab = "settings"; profileView = null; threadView = null; mobileMenuOpen = false;
          render();
        },
      }, [
        el("span", { class: "icon", text: "\u{2795}" }),
        el("div", { class: "identity-meta" }, [el("div", { class: "name", text: "Create profile" })]),
      ]));
      return;
    }
    const p = identityState.profile || {};
    const name = p.display_name || p.handle || ctx.own_handle || "";
    bar.appendChild(el("button", {
      class: "identity-card", title: p.handle || ctx.own_handle || "",
      onclick: (e) => {
        e.stopPropagation();
        currentTab = "profile"; profileView = null; threadView = null; mobileMenuOpen = false;
        render();
      },
    }, [
      avatarEl(p.avatar_url, name),
      el("div", { class: "identity-meta" }, [
        el("div", { class: "name", text: name || "…" }),
        el("div", { class: "handle muted", text: "@" + (p.handle || ctx.own_handle || "") }),
      ]),
    ]));
  }

  function renderSidebar() {
    const shell = document.getElementById("shell");
    shell.classList.toggle("collapsed", sidebarCollapsed);
    shell.classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar");
    bar.innerHTML = "";
    if (!ctx) return;
    if (mobileMenuOpen) {
      bar.appendChild(el("button", {
        class: "nav-item", title: "Close menu",
        onclick: () => { mobileMenuOpen = false; render(); },
      }, [
        el("span", { class: "icon", text: "✕" }),
        el("span", { class: "label", text: "Close" }),
      ]));
    }
    const anyOverlayShowing = !!(profileView || threadView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !ctx.is_admin) return;
      bar.appendChild(el("button", {
        class: "nav-item" + (!anyOverlayShowing && t.id === currentTab ? " active" : ""),
        title: t.label,
        onclick: () => {
          currentTab = t.id;
          profileView = null; threadView = null;
          mobileMenuOpen = false;
          render();
        },
      }, [
        el("span", { class: "icon", text: t.icon }),
        el("span", { class: "label", text: t.label }),
      ]));
    });
    renderIdentityCard(bar);
    bar.appendChild(el("button", {
      id: "sidebar-toggle", class: "nav-item", title: sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar",
      onclick: () => {
        sidebarCollapsed = !sidebarCollapsed;
        try { localStorage.setItem("bluesky-bridge-sidebar-collapsed", sidebarCollapsed ? "1" : "0"); } catch (e) {}
        renderSidebar();
      },
    }, [
      el("span", { class: "icon", text: sidebarCollapsed ? "»" : "«" }),
      el("span", { class: "label", text: "Collapse" }),
    ]));
  }

  function placeholder(app, text) {
    app.appendChild(el("div", { class: "placeholder", text: text }));
  }

  function render() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (!ctx) return;

    const goingToHome = !profileView && !threadView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }

    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (currentTab === "home") renderHomeTimeline(app);
    else if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin" && ctx.is_admin) renderAdminTab(app);
    else renderHomeTimeline(app);
  }

  // -- Home: Bluesky feeds --------------------------------------------------------

  function timeAgo(iso) {
    if (!iso) return "";
    const diff = (Date.now() - new Date(iso).getTime()) / 1000;
    if (diff < 60) return "now";
    if (diff < 3600) return Math.floor(diff / 60) + "m";
    if (diff < 86400) return Math.floor(diff / 3600) + "h";
    if (diff < 86400 * 7) return Math.floor(diff / 86400) + "d";
    return new Date(iso).toLocaleDateString();
  }

  function fullDateTime(iso) {
    if (!iso) return "";
    try {
      return new Date(iso).toLocaleString(undefined, { dateStyle: "long", timeStyle: "short" });
    } catch (e) {
      return new Date(iso).toString();
    }
  }

  function renderSkeletonCard() {
    return el("div", { class: "skel-card" }, [
      el("div", { class: "avatar skel" }),
      el("div", { class: "skel-lines" }, [
        el("div", { class: "skel", style: "width:40%" }),
        el("div", { class: "skel", style: "width:90%" }),
        el("div", { class: "skel", style: "width:65%" }),
      ]),
    ]);
  }

  function importPost(post, btn, onDone) {
    if (btn) btn.disabled = true;
    api("/widget/api/import", { method: "POST", body: { url: post.uri, room_id: roomId } })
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

  function renderQuoteCard(q) {
    const card = el("div", { class: "quote-card clickable", onclick: (e) => { e.stopPropagation(); openThreadView(q.uri); } }, [
      el("div", { class: "post-header" }, [
        el("div", { class: "post-header-left" }, [
          avatarEl(q.author.avatar_url, q.author.display_name, "sm"),
          el("span", { class: "name", text: q.author.display_name }),
          el("span", { class: "handle", text: "@" + q.author.handle }),
        ]),
        el("div", { class: "post-header-right" }, [el("span", { class: "time muted", text: timeAgo(q.created_at) })]),
      ]),
    ]);
    const content = el("div", { class: "post-content" });
    content.innerHTML = q.content_html || "";
    card.appendChild(content);
    return card;
  }

  function renderExternalCard(x) {
    const children = [];
    if (x.thumb) children.push(el("img", { class: "external-thumb", src: x.thumb, alt: "", loading: "lazy" }));
    children.push(el("div", { class: "external-meta" }, [
      el("div", { class: "external-title", text: x.title || x.uri }),
      x.description ? el("div", { class: "external-desc muted", text: x.description }) : el("span"),
      el("div", { class: "external-host muted", text: (function () { try { return new URL(x.uri).hostname; } catch (e) { return ""; } })() }),
    ]));
    return el("a", { class: "external-card", href: x.uri, target: "_blank", rel: "noopener" }, children);
  }

  function renderPostCard(post, onChange, opts) {
    const focused = !!(opts && opts.focused);
    const children = [];
    if (post.reposted_by) {
      const b = post.reposted_by;
      const line = el("div", { class: "boosted-by clickable", text: "\u{1F501} " + (b.display_name || b.handle) + " reposted" });
      line.addEventListener("click", (e) => { e.stopPropagation(); openAccountProfile(b.did || b.handle); });
      children.push(line);
    }
    if (post.in_reply_to) {
      const hint = post.reply_hint_display_name || post.reply_hint_handle;
      children.push(el("div", {
        class: "reply-to-line",
        text: "↩ Reply to " + (hint ? hint + "'s post" : "a post"),
        onclick: (e) => { e.stopPropagation(); openThreadView(post.in_reply_to); },
      }));
    }
    const openAuthor = (e) => { if (e) e.stopPropagation(); openAccountProfile(post.author.did || post.author.handle); };
    const headerLeft = el("div", { class: "post-header-left" }, [
      el("span", { class: "name clickable", text: post.author.display_name, onclick: openAuthor }),
      el("span", { class: "handle clickable", text: "@" + post.author.handle, onclick: openAuthor }),
    ]);
    const headerRightChildren = [];
    if (!focused) {
      headerRightChildren.push(el("a", {
        class: "time", text: timeAgo(post.created_at), title: fullDateTime(post.created_at),
        href: post.url, target: "_blank", rel: "noopener",
      }));
    }
    headerRightChildren.push(el("button", {
      class: "view-icon-btn", text: "↗", title: "Open on Bluesky",
      onclick: (e) => { e.stopPropagation(); window.open(post.url, "_blank", "noopener"); },
    }));
    const header = el("div", { class: "post-header" }, [headerLeft, el("div", { class: "post-header-right" }, headerRightChildren)]);
    const content = el("div", { class: "post-content" });
    content.innerHTML = post.content_html || "";
    children.push(header, content);
    if (post.media && post.media.length) {
      const mediaItems = post.media.slice(0, 4);
      const mediaClass = "post-media" + (mediaItems.length === 1 ? " single" : "");
      children.push(el("div", { class: mediaClass }, mediaItems.map((m) => {
        const link = el("a", { href: m.full_url || m.url, target: "_blank", rel: "noopener", class: m.type === "video" ? "video-thumb" : "" }, [
          el("img", { src: m.url, alt: m.description || "", loading: "lazy" }),
        ]);
        if (m.type === "video") link.appendChild(el("span", { class: "video-play", text: "▶" }));
        return link;
      })));
    }
    if (post.external) children.push(renderExternalCard(post.external));
    if (post.quote) children.push(renderQuoteCard(post.quote));
    if (focused) {
      children.push(el("div", { class: "post-timestamp-full", text: fullDateTime(post.created_at) }));
    }
    const counts = post.counts || { replies: 0, reposts: 0, likes: 0 };
    children.push(el("div", { class: "post-counts" }, [
      el("span", { class: "count-item", text: "\u{1F4AC} " + counts.replies, title: "Replies" }),
      el("span", { class: "count-item", text: "\u{1F501} " + counts.reposts, title: "Reposts and quotes" }),
      el("span", { class: "count-item", text: "♥ " + counts.likes, title: "Likes" }),
    ]));
    const actions = el("div", { class: "post-actions" });
    if (post.already_imported) {
      actions.appendChild(el("a", {
        class: "imported", text: "View on Matrix",
        href: matrixToUrl(post.matrix_room_id, post.matrix_event_id),
        target: "_blank", rel: "noopener",
      }));
    } else {
      actions.appendChild(el("button", {
        text: "⬇ Import", title: "Import", "aria-label": "Import",
        onclick: (e) => { e.stopPropagation(); importPost(post, e.target, onChange); },
      }));
    }
    children.push(actions);
    const card = el("div", { class: "post-card" }, [
      avatarEl(post.author.avatar_url, post.author.display_name, "clickable", "", openAuthor),
      el("div", { class: "post-body" }, children),
    ]);
    card.addEventListener("click", (e) => {
      if (e.target.closest("a, button, .clickable")) return;
      openThreadView(post.uri);
    });
    card.classList.add("open-thread");
    return card;
  }

  let homeState = null;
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

  function feedOptions(selected) {
    const seen = new Set();
    const groups = [];
    const builtin = ((feedCatalog && feedCatalog.builtin) || [
      { id: "following", label: "Following", available: !!ctx.has_profile },
      { id: "discover", label: "Discover", available: true },
    ]).map((f) => {
      seen.add(f.id);
      return { value: f.id, label: f.label + (f.available ? "" : " (needs a Bluesky identity)") };
    });
    groups.push({ label: null, options: builtin });
    const own = loadUserFeeds().filter((f) => !seen.has(f.uri)).map((f) => { seen.add(f.uri); return { value: f.uri, label: f.display_name || f.uri }; });
    if (own.length) groups.push({ label: "Your feeds", options: own });
    const suggested = ((feedCatalog && feedCatalog.suggested) || []).filter((f) => !seen.has(f.uri)).map((f) => {
      seen.add(f.uri);
      return { value: f.uri, label: f.display_name + (f.creator_handle ? " by @" + f.creator_handle : "") };
    });
    if (suggested.length) groups.push({ label: "Suggested feeds", options: suggested });
    if (selected && !seen.has(selected)) groups[0].options.push({ value: selected, label: selected });
    groups.push({ label: null, options: [{ value: "__add__", label: "+ Add feed…" }] });
    return groups;
  }

  function openAddFeedModal(onAdded, initial) {
    const body = el("div", { class: "card profile-modal" });
    const input = el("input", { type: "text", placeholder: "https://bsky.app/profile/…/feed/…", value: initial || "" });
    const errorBox = el("div", { class: "form-error", style: "display:none" });
    const preview = el("div");
    body.appendChild(el("div", { class: "row" }, [
      el("h2", { text: "Add a feed" }),
      el("button", { class: "modal-close", text: "✕", onclick: closeModal, style: "margin-left:auto" }),
    ]));
    body.appendChild(el("div", { class: "sub", text: "Paste a feed's link from bsky.app (or its at:// address)." }));
    function lookUp(btn) {
      const value = input.value.trim();
      if (!value) return;
      errorBox.style.display = "none";
      preview.innerHTML = "";
      if (btn) btn.disabled = true;
      api("/widget/api/browse/feed_info?feed=" + encodeURIComponent(value))
        .then((feed) => {
          preview.appendChild(el("div", { class: "account-card" }, [
            avatarEl(feed.avatar_url, feed.display_name, "sm"),
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: feed.display_name }),
              el("div", { class: "handle", text: feed.creator_handle ? "by @" + feed.creator_handle : feed.uri }),
              feed.description ? el("div", { class: "handle", text: feed.description }) : el("span"),
            ]),
            primaryButton("\u{2795}", "Add", () => {
              addUserFeed(feed);
              closeModal();
              toast("Added " + feed.display_name + ".", true);
              onAdded(feed.uri);
            }),
          ]));
        })
        .catch((e) => { errorBox.textContent = e.message; errorBox.style.display = ""; })
        .finally(() => { if (btn) btn.disabled = false; });
    }
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") lookUp(null); });
    body.appendChild(el("div", { class: "row" }, [input, plainButton("\u{1F50D}", "Look up", (e) => lookUp(e.target))]));
    body.appendChild(errorBox);
    body.appendChild(preview);
    openModal(body);
    setTimeout(() => input.focus(), 0);
    if (initial) lookUp(null);
  }

  function renderAccountResults(container, accounts) {
    accounts.forEach((a) => {
      container.appendChild(el("div", {
        class: "account-card clickable", onclick: () => openAccountProfile(a.did || a.handle),
      }, [
        avatarEl(a.avatar_url, a.display_name, "sm"),
        el("div", { class: "meta" }, [
          el("div", { class: "name", text: a.display_name }),
          el("div", { class: "handle", text: "@" + a.handle }),
        ]),
      ]));
    });
  }

  function renderHomeTimeline(app) {
    if (!homeState) {
      homeState = { feed: loadFeedChoice(), cursor: "", posts: [], loading: false, done: false, needsProfile: false, scrollY: 0 };
    }
    const state = homeState;

    const searchInput = el("input", { type: "text", placeholder: "Search accounts and posts, or paste a bsky.app link" });
    const searchResults = el("div", { class: "list" });
    function switchToFeed(f) {
      state.feed = f;
      state.posts = []; state.cursor = ""; state.done = false; state.needsProfile = false; state.scrollY = 0;
      saveFeedChoice(f);
      render();
    }
    const feedSelect = el("select", {
      onchange: () => {
        const v = feedSelect.value;
        if (v === "__add__") {
          openAddFeedModal(switchToFeed);
          feedSelect.value = state.feed;
          return;
        }
        switchToFeed(v);
      },
    });
    function fillFeedSelect() {
      feedSelect.innerHTML = "";
      feedOptions(state.feed).forEach((g) => {
        const parent = g.label ? el("optgroup", { label: g.label }) : feedSelect;
        g.options.forEach((o) => {
          const attrs = { value: o.value, text: o.label };
          if (o.value === state.feed) attrs.selected = "selected";
          parent.appendChild(el("option", attrs));
        });
        if (g.label) feedSelect.appendChild(parent);
      });
    }
    fillFeedSelect();
    if (!feedCatalog) {
      api("/widget/api/browse/feeds").then((data) => { feedCatalog = data; fillFeedSelect(); }).catch(() => {});
    }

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
        const data = await api("/widget/api/browse/search?q=" + encodeURIComponent(q));
        searchResults.innerHTML = "";
        if (data.accounts.length) {
          searchResults.appendChild(el("h2", { text: "Accounts", style: "margin-top:10px" }));
          renderAccountResults(searchResults, data.accounts);
        }
        if (data.posts.length) {
          searchResults.appendChild(el("h2", { text: "Posts", style: "margin-top:10px" }));
          const box = el("div", { class: "card", style: "padding:0" });
          data.posts.forEach((p) => box.appendChild(renderLiveCard(p)));
          searchResults.appendChild(box);
        } else if (data.posts_need_profile) {
          searchResults.appendChild(el("div", { class: "muted", text: "Searching posts needs a Bluesky identity here." }));
        }
        if (!data.accounts.length && !data.posts.length) {
          searchResults.appendChild(el("div", { class: "muted", text: "Nothing found." }));
        }
        searchResults.appendChild(el("div", { class: "row", style: "margin-top:8px" }, [
          plainButton("\u{2715}", "Clear results", () => { searchResults.innerHTML = ""; searchInput.value = ""; }),
        ]));
      } catch (err) { searchResults.innerHTML = ""; toast(err.message, false); }
    }
    searchInput.addEventListener("keydown", (e) => { if (e.key === "Enter") runSearch(); });

    const goBtn = primaryButton("\u{1F50D}", "Go", runSearch);
    const browseRow = [feedSelect];
    if (loadUserFeeds().some((f) => f.uri === state.feed)) {
      browseRow.push(dangerButton("\u{1F5D1}\u{FE0F}", "Remove", withConfirm("Remove this feed from your list?", () => {
        removeUserFeed(state.feed);
        switchToFeed("discover");
      })));
    }
    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Browse Bluesky" }),
      el("div", { class: "row" }, [searchInput, goBtn]),
      searchResults,
      el("div", { class: "row" }, browseRow),
    ]));

    const feed = el("div", { class: "card" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    function renderFeedList() {
      feed.innerHTML = "";
      if (state.needsProfile) {
        feed.appendChild(el("div", { class: "placeholder" }, [
          el("div", { text: "The Following feed needs a Bluesky identity here.", style: "margin-bottom:10px" }),
          primaryButton("\u{2699}\u{FE0F}", "Get one in Settings", () => { currentTab = "settings"; render(); }),
        ]));
        return;
      }
      if (!state.posts.length && !state.loading) {
        feed.appendChild(el("div", { class: "placeholder", text: "Nothing to show yet." }));
        return;
      }
      state.posts.forEach((p) => feed.appendChild(renderPostCard(p, renderFeedList)));
      if (state.loading) { for (let i = 0; i < 3; i++) feed.appendChild(renderSkeletonCard()); }
    }

    async function loadMore() {
      if (state.loading || state.done) return;
      state.loading = true;
      renderFeedList();
      try {
        const data = await api(
          "/widget/api/browse/timeline?feed=" + encodeURIComponent(state.feed) +
          (state.cursor ? "&cursor=" + encodeURIComponent(state.cursor) : "")
        );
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
        state.done = true;
        toast(e.message, false);
      } finally {
        state.loading = false;
        renderFeedList();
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

  function profileBanner(bannerUrl, onUpload) {
    const wrap = el("div", { class: "profile-banner-wrap" + (bannerUrl ? "" : " profile-banner-empty") });
    if (bannerUrl) wrap.appendChild(el("img", { class: "profile-banner-img", src: bannerUrl, alt: "" }));
    if (onUpload) {
      const fileInput = el("input", { type: "file", accept: "image/*", style: "display:none" });
      fileInput.addEventListener("change", () => { if (fileInput.files[0]) onUpload(fileInput.files[0]); });
      wrap.appendChild(el("button", { class: "banner-edit-btn", text: "✎", title: "Change banner", onclick: () => fileInput.click() }));
      wrap.appendChild(fileInput);
    }
    return wrap;
  }

  function appendProfileIdentity(page, avatarUrl, name, handle, actionsNode, onAvatarUpload) {
    const avatar = avatarEl(avatarUrl, name, "profile-avatar-xl");
    let avatarNode = avatar;
    if (onAvatarUpload) {
      const fileInput = el("input", { type: "file", accept: "image/*", style: "display:none" });
      fileInput.addEventListener("change", () => { if (fileInput.files[0]) onAvatarUpload(fileInput.files[0]); });
      avatarNode = el("div", { class: "avatar-edit-wrap" }, [
        avatar,
        el("button", { class: "banner-edit-btn avatar-edit-btn", text: "✎", title: "Change avatar", onclick: () => fileInput.click() }),
        fileInput,
      ]);
    }
    page.appendChild(el("div", { class: "profile-header-row" }, [avatarNode, actionsNode || el("div", {})]));
    page.appendChild(el("div", { class: "profile-name", text: name }));
    page.appendChild(el("div", { class: "profile-handle" }, [
      el("span", { text: "@" + handle }),
      el("button", {
        class: "copy-btn", text: "⧉", title: "Copy handle",
        onclick: () => { try { navigator.clipboard.writeText(handle); toast("Copied.", true); } catch (e) {} },
      }),
    ]));
  }

  function renderProfilePostFeed(page, actor) {
    page.appendChild(el("h2", { text: "Posts" }));
    const feed = el("div", {});
    const sentinel = el("div");
    page.appendChild(feed);
    page.appendChild(sentinel);
    let cursor = "", loading = false, done = false;
    function loadMorePosts() {
      if (loading || done) return;
      loading = true;
      api("/widget/api/browse/profile/posts?actor=" + encodeURIComponent(actor) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""))
        .then((data) => {
          if (!data.posts.length && !cursor) feed.appendChild(el("div", { class: "muted", text: "No posts yet." }));
          data.posts.forEach((post) => feed.appendChild(renderLiveCard(post)));
          cursor = data.cursor || "";
          done = !cursor;
        })
        .catch(() => { done = true; })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openImportFollowsModal() {
    const handleInput = el("input", { type: "text", placeholder: "your-old-account.bsky.social" });
    const fileInput = el("input", { type: "file", accept: ".csv,.txt,text/plain,text/csv" });
    const body = el("div", { class: "card profile-modal" }, [
      el("div", { class: "row" }, [
        el("h2", { text: "Import follows", style: "margin:0;" }),
        el("button", { class: "modal-close", text: "✕", onclick: closeModal, style: "margin-left:auto" }),
      ]),
      el("div", { class: "sub", text: "Follow everyone another Bluesky account follows, your old account say." }),
      el("div", { class: "row" }, [
        handleInput,
        primaryButton("\u{1F4E5}", "Import their follows", (e) => {
          const handle = handleInput.value.trim();
          if (!handle) { toast("Enter a handle first.", false); return; }
          e.target.disabled = true;
          api("/widget/api/import_follows_from", { method: "POST", body: { room_id: roomId, handle: handle } })
            .then(() => { toast("Importing. A summary will be posted in this room when it's done.", true); closeModal(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { e.target.disabled = false; });
        }),
      ]),
      el("div", { class: "sub", text: "Or a file listing handles, DIDs or bsky.app profile links, one per line." }),
      el("div", { class: "row" }, [fileInput]),
      el("div", { class: "row modal-actions" }, [
        primaryButton("\u{1F4E5}", "Import file", async (e) => {
          const file = fileInput.files[0];
          if (!file) { toast("Choose a file first.", false); return; }
          e.target.disabled = true;
          try {
            const result = await api("/widget/api/import_follows?room_id=" + encodeURIComponent(roomId), {
              method: "POST", headers: { "Content-Type": "text/plain" }, raw: file,
            });
            toast("Importing " + result.count + " follows. A summary will be posted in this room when it's done.", true);
            closeModal();
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
      ]),
    ]);
    openModal(body);
  }

  function openAccountProfile(actor) {
    if (!actor) return;
    profileView = { actor: actor };
    threadView = null;
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function openThreadView(uri) {
    if (!uri) return;
    threadView = { uri: uri };
    profileView = null;
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function uploadImage(path, file) {
    return api(path, { method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file });
  }

  function renderGetStartedCard(app) {
    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Get started" }),
      el("div", { class: "sub", text: "You don't have a Bluesky identity here yet. Creating one registers a handle under " + ctx.domain + ", publicly and permanently, and gives you a Profile Room: what you post there is published on Bluesky." }),
      el("div", { class: "row" }, [
        primaryButton("\u{2728}", "Create my profile", withConfirm(
          "Create your Bluesky identity? It is registered publicly and permanently.",
          (btn) => doAction("/widget/api/create_profile", {}, btn)
        )),
      ]),
    ]));
  }

  function renderOwnProfileTab(app) {
    if (!ctx.has_profile) { renderGetStartedCard(app); return; }
    const page = el("div", { class: "profile-page" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(page);

    function refresh() {
      return api("/widget/api/profile").then((s) => { identityState.profile = s; renderSidebar(); renderOwn(s); });
    }
    function afterUpload(promise, what) {
      promise.then(() => { toast(what + " updated.", true); return refresh(); }).catch((err) => toast(err.message, false));
    }
    function renderOwn(s) {
      page.innerHTML = "";
      page.appendChild(profileBanner(s.banner_url, s.room_id ? (file) => afterUpload(
        uploadImage("/widget/api/upload_banner?room_id=" + encodeURIComponent(roomId), file), "Banner") : null));
      const followingStat = el("div", { class: "profile-stat clickable", text: "Following: " + s.follows_count + "  ›" });
      followingStat.addEventListener("click", openFollowingList);
      const statsBox = el("div", { class: "profile-stats" }, [
        el("div", { class: "profile-stat", text: "Followers: " + s.followers_count }),
        followingStat,
        el("div", { class: "profile-stat", text: "Posts: " + s.posts_count }),
      ]);
      appendProfileIdentity(page, s.avatar_url, s.display_name || s.handle, s.handle, statsBox,
        s.room_id ? (file) => afterUpload(uploadImage("/widget/api/upload_avatar", file), "Avatar") : null);
      if (s.bio_html) { const bio = el("div", { class: "profile-bio" }); bio.innerHTML = s.bio_html; page.appendChild(bio); }
      if (!s.indexed) {
        page.appendChild(el("div", { class: "sub", text: "Bluesky doesn't show this account yet. It appears once your first post or profile change reaches the network." }));
      }
      const links = [el("a", { href: s.url, target: "_blank", rel: "noopener", text: "View on Bluesky →" })];
      if (s.room_id) {
        links.push(document.createTextNode("  ·  "));
        links.push(el("a", { href: matrixToUrl(s.room_id, null), text: "Open your Profile Room →" }));
      }
      page.appendChild(el("div", { class: "sub" }, links));

      if (s.room_id) {
        const nameInput = el("input", { type: "text", value: s.room_name || "", placeholder: "Display name", maxlength: "64" });
        const bioInput = el("textarea", { class: "form-textarea", rows: "3", placeholder: "Bio", maxlength: "256" });
        bioInput.value = s.room_topic || "";
        page.appendChild(el("div", { class: "card" }, [
          el("h2", { text: "Edit profile" }),
          el("div", { class: "sub", text: "Your display name and bio are your Profile Room's name and topic." }),
          el("div", { class: "row" }, [nameInput]),
          el("div", { class: "row" }, [bioInput]),
          el("div", { class: "row" }, [
            primaryButton("\u{1F4BE}", "Save", (e) => {
              e.target.disabled = true;
              api("/widget/api/profile", { method: "POST", body: { display_name: nameInput.value, bio: bioInput.value } })
                .then(() => { toast("Profile updated.", true); return refresh(); })
                .catch((err) => toast(err.message, false))
                .finally(() => { e.target.disabled = false; });
            }),
          ]),
        ]));
      } else {
        page.appendChild(el("div", { class: "sub", text: "Link a Profile Room (Settings) to edit your profile." }));
      }
      if (s.indexed) renderProfilePostFeed(page, s.did);
    }
    refresh().catch(() => {
      page.innerHTML = "";
      page.appendChild(el("div", { class: "muted", text: "Couldn't load your profile." }));
    });
  }

  function renderProfilePage(app, view) {
    app.appendChild(el("button", { class: "back-link", text: "← Back", onclick: () => { profileView = null; render(); } }));
    const page = el("div", { class: "profile-page" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(page);

    function profileAction(path, p, btn) {
      if (btn) btn.disabled = true;
      return api(path, { method: "POST", body: { room_id: roomId, handle: p.handle || p.did } })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderAccount(p) {
      page.innerHTML = "";
      page.appendChild(profileBanner(p.banner_url, null));
      let actions;
      if (p.is_self || p.is_local) {
        actions = el("div", { class: "row" }, [el("span", { class: "badge", text: p.is_self ? "You" : "On this server" })]);
      } else if (!ctx.has_profile) {
        actions = el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Followers: " + p.followers_count }),
          el("div", { class: "profile-stat", text: "Following: " + p.follows_count }),
        ]);
      } else {
        actions = el("div", { class: "row" }, [
          p.is_following
            ? dangerButton("\u{2796}", "Unfollow", (e) => profileAction("/widget/api/unfollow", p, e.target))
            : primaryButton("\u{2795}", "Follow", (e) => profileAction("/widget/api/follow", p, e.target)),
          plainButton("\u{1F4AC}", "Chat", (e) => profileAction("/widget/api/chat", p, e.target)),
        ]);
      }
      appendProfileIdentity(page, p.avatar_url, p.display_name, p.handle, actions);
      if (p.bio_html) { const bio = el("div", { class: "profile-bio" }); bio.innerHTML = p.bio_html; page.appendChild(bio); }
      page.appendChild(el("div", { class: "sub", text: p.followers_count + " followers · " + p.follows_count + " following · " + p.posts_count + " posts" }));
      const row = el("div", { class: "row" });
      if (ctx.has_profile && !p.is_self && !p.is_local) {
        row.appendChild(p.is_blocked
          ? plainButton("\u{1F513}", "Unblock", (e) => profileAction("/widget/api/unblock", p, e.target))
          : dangerButton("\u{1F6AB}", "Block", withConfirm(
              "Block @" + p.handle + "? This also unfollows them.",
              (btn) => profileAction("/widget/api/block", p, btn)
            )));
      }
      if (p.room_id) row.appendChild(linkButton("", "View on Matrix", matrixToUrl(p.room_id, null)));
      if (row.childNodes.length) page.appendChild(row);
      page.appendChild(el("div", { class: "sub" }, [el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on Bluesky →" })]));
      renderProfilePostFeed(page, p.did);
    }
    function refresh() {
      return api("/widget/api/browse/profile?actor=" + encodeURIComponent(view.actor)).then((p) => { renderAccount(p); return p; });
    }
    refresh().catch((e) => {
      page.innerHTML = "";
      page.appendChild(el("div", { class: "muted", text: e.message || "Couldn't load that profile." }));
    });
  }

  // -- thread view (ancestors up to the root, the post, its replies) -------

  function renderThreadPage(app, view) {
    app.appendChild(el("button", { class: "back-link", text: "← Back", onclick: () => { threadView = null; render(); } }));
    const page = el("div", { class: "profile-page thread-page" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(page);

    api("/widget/api/browse/thread?uri=" + encodeURIComponent(view.uri)).then((data) => {
      page.innerHTML = "";
      if (!data.post) {
        page.appendChild(el("div", { class: "muted", text: "Couldn't load that post." }));
        return;
      }
      const rootChain = el("div", { class: "thread-chain" });
      const chain = (data.ancestors || []).concat([data.post]);
      chain.forEach((p, i) => {
        const isFocus = i === chain.length - 1;
        const card = renderLiveCard(p, { focused: isFocus });
        card.classList.add(isFocus ? "thread-focus" : "thread-ancestor");
        if (!isFocus) card.classList.add("chain-link");
        rootChain.appendChild(card);
      });
      page.appendChild(rootChain);

      if (data.replies && data.replies.length) {
        page.appendChild(el("h2", { text: "Replies" }));
        data.replies.forEach((reply) => {
          const branch = el("div", { class: "card" });
          const replyCard = renderLiveCard(reply);
          if (reply.op_reply) {
            replyCard.classList.add("chain-link");
            branch.appendChild(replyCard);
            branch.appendChild(renderLiveCard(reply.op_reply));
          } else {
            branch.appendChild(replyCard);
          }
          page.appendChild(branch);
        });
      }
    }).catch((e) => {
      page.innerHTML = "";
      page.appendChild(el("div", { class: "muted", text: e.message || "Couldn't load that thread." }));
    });
  }

  function openFollowingList() {
    const body = el("div", { class: "card profile-modal" }, [el("div", { class: "muted", text: "Loading…" })]);
    openModal(body);
    function load() {
      api("/widget/api/following").then((data) => {
        body.innerHTML = "";
        body.appendChild(el("div", { class: "row" }, [
          el("h2", { text: "Following", style: "margin:0;" }),
          el("button", {
            class: "modal-close", text: "\u{2B07} Import Follows", title: "Import Follows", "aria-label": "Import Follows", style: "margin-left:auto;font-size:13px;",
            onclick: () => openImportFollowsModal(),
          }),
          el("button", { class: "modal-close", text: "✕", onclick: closeModal }),
        ]));
        body.appendChild(el("div", { class: "sub", text: "Accounts followed through this bridge." }));
        if (!data.following.length) { body.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        body.appendChild(el("div", { class: "list" }, data.following.map((f) =>
          el("div", { class: "list-item" }, [
            el("span", { class: "clickable", text: "@" + f.handle, onclick: () => { closeModal(); openAccountProfile(f.did); } }),
            plainButton("\u{2796}", "Unfollow", (e) => doAction("/widget/api/unfollow", { handle: f.did }, e.target).then(load)),
          ])
        )));
      }).catch(() => { body.innerHTML = ""; body.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  // -- Room recovery -------------------------------------------------------

  const _RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself." }),
      list,
    ]));

    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        _RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { style: "min-width:0;" }, [
            el("div", { text: row.label, style: "font-weight:600;font-size:13px;" }),
          ]);
          if (info.room_id) {
            meta.appendChild(el("div", {
              class: "muted", text: info.room_id,
              style: "font-size:11px;font-family:monospace;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;",
            }));
          }
          let actionBtn;
          if (info.status === "open") {
            actionBtn = linkButton("\u{2197}\u{FE0F}", "Open", matrixToUrl(info.room_id, null));
          } else if (info.status === "not_created") {
            actionBtn = el("button", { disabled: "disabled", text: "Not Created", title: "Not created yet", "aria-label": "Not created yet" });
          } else {
            actionBtn = plainButton("\u{1F504}", "Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind, room_id: roomId } })
                .then(() => { toast("Invited, check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          list.appendChild(el("div", { class: "list-item" }, [meta, actionBtn]));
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
    app.appendChild(el("div", { class: "row" }, [
      toggleButton("\u{1F514}", "Notifications", settingsSubTab === "notifications", () => { settingsSubTab = "notifications"; render(); }),
      toggleButton("\u{2699}\u{FE0F}", "General", settingsSubTab === "general", () => { settingsSubTab = "general"; render(); }),
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as "set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "card" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your notifications room. The same settings as \"" + (ctx.command_prefix || "]") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "card" }, [el("h2", { text: "Posting" })]);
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
          card.appendChild(el("div", { class: "row" }, [
            toggleButton(s.value ? "\u{2705}" : "\u{1F6AB}", s.label + ": " + (s.value ? "on" : "off"), s.value, (e) => {
              e.target.disabled = true;
              api(path, { method: "POST", body: { key: s.key, value: !s.value } })
                .then(() => { toast("Done.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            }),
          ]));
          card.appendChild(el("div", { class: "sub", text: s.description }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderGeneralSettings(app) {
    renderThisRoomSection(app);
    if (!ctx.has_profile) { renderGetStartedCard(app); return; }
    renderPreferencesCard(app);
    renderRoomRecoveryCard(app);
    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Follows" }),
      el("div", { class: "sub", text: "Bring over who you follow from another Bluesky account, or from a file." }),
      el("div", { class: "row" }, [
        plainButton("\u{1F465}", "Following list", openFollowingList),
        plainButton("\u{1F4E5}", "Import follows", openImportFollowsModal),
      ]),
    ]));
  }

  // What can be done in the room the widget is in: each action applies to
  // this room, and answers in it like its command does.
  function renderThisRoomSection(app) {
    const kind = ctx.room.kind;
    const r = ctx.room;
    if (kind === "profile") {
      const card = el("div", { class: "card" }, [el("h2", { text: "This room: " + (r.is_owner ? "your profile" : "@" + r.handle + "'s profile") })]);
      if (r.is_owner) {
        card.appendChild(el("div", { class: "row" }, [
          plainButton("\u{1F501}", "Replace this room", withConfirm(
            "Create a fresh Profile Room and retire this one?",
            (btn) => doAction("/widget/api/replace_room", {}, btn)
          )),
          dangerButton("\u{2702}\u{FE0F}", "Unlink profile", withConfirm(
            "Detach this room from your Bluesky identity? Nothing posted here is published until you link a room again.",
            (btn) => doAction("/widget/api/unlink_profile", {}, btn)
          )),
          dangerButton("\u{1F5D1}\u{FE0F}", "Delete profile", withConfirm(
            "Start deleting your Bluesky identity? You confirm it in the room itself.",
            (btn) => api("/widget/api/delete_profile", { method: "POST", body: { room_id: roomId } })
              .then(() => toast("Check the room: reply \"confirm\" to the bot's message there to go ahead.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; })
          )),
        ]));
      } else {
        card.appendChild(el("div", { class: "row" }, [
          plainButton("\u{1F441}\u{FE0F}", "View profile", () => openAccountProfile(r.did)),
        ]));
      }
      app.appendChild(card);
    } else if (kind === "remote") {
      const card = el("div", { class: "card" }, [
        el("h2", { text: "This room: " + (r.display_name || "@" + r.handle) }),
        el("div", { class: "row" }, [
          plainButton("\u{1F441}\u{FE0F}", "View full profile", () => openAccountProfile(r.did)),
          r.is_following ? el("span", { class: "badge", text: "Following" }) : null,
        ].filter(Boolean)),
      ]);
      if (ctx.has_profile) {
        const backfillRow = el("div", { class: "row" }, [
          primaryButton("\u{2B07}\u{FE0F}", "Backfill latest " + ctx.backfill_default_count + " posts", (e) => doAction("/widget/api/backfill", {}, e.target)),
        ]);
        if (ctx.is_admin) {
          const countInput = el("input", { type: "number", min: "1", placeholder: "custom count" });
          backfillRow.appendChild(countInput);
          backfillRow.appendChild(plainButton("\u{2B07}\u{FE0F}", "Backfill custom amount", (e) =>
            doAction("/widget/api/backfill", { count: parseInt(countInput.value || "0", 10) }, e.target)));
          backfillRow.appendChild(plainButton("\u{1F501}", "Replace this room", withConfirm(
            "Create a fresh room for @" + r.handle + " and retire this one?",
            (btn) => doAction("/widget/api/replace_room", {}, btn)
          )));
        }
        card.appendChild(backfillRow);
      }
      app.appendChild(card);
    } else if (kind === "chat") {
      const card = el("div", { class: "card" }, [el("h2", { text: "This room: Chat" + (r.handle ? " with @" + r.handle : "") })]);
      if (r.is_owner) {
        card.appendChild(el("div", { class: "row" }, [
          plainButton("\u{1F501}", "Replace this room", withConfirm(
            "Create a fresh room for this chat and retire this one?",
            (btn) => doAction("/widget/api/replace_room", {}, btn)
          )),
          dangerButton("\u{1F6AB}", "Block", withConfirm(
            "Block this account?",
            (btn) => doAction("/widget/api/block", { handle: r.did }, btn)
          )),
        ]));
      }
      app.appendChild(card);
    } else if (kind === "notifications") {
      const card = el("div", { class: "card" }, [
        el("h2", { text: "This room: Notifications" }),
        el("div", { class: "sub", text: "Where you hear about follows, likes, reposts, replies, mentions and quotes on Bluesky." }),
      ]);
      if (r.is_owner) {
        card.appendChild(el("div", { class: "row" }, [
          plainButton("\u{1F501}", "Replace this room", withConfirm(
            "Create a fresh notifications room and retire this one?",
            (btn) => doAction("/widget/api/replace_room", {}, btn)
          )),
        ]));
      }
      app.appendChild(card);
    } else if (kind === "space") {
      app.appendChild(el("div", { class: "card" }, [
        el("h2", { text: "This room: your space" }),
        el("div", { class: "sub", text: "Holds every room the bridge manages for you." }),
      ]));
    } else if (!ctx.has_profile_room) {
      app.appendChild(el("div", { class: "card" }, [
        el("h2", { text: "This room" }),
        el("div", { class: "sub", text: "You can make it your Profile Room: what you post here is then published on Bluesky, and its name, topic and avatar become your profile's." }),
        el("div", { class: "row" }, [
          plainButton("\u{1F517}", "Make this my Profile Room", withConfirm(
            "Make this room your Bluesky profile? Everything you post here from then on is published publicly." +
              (ctx.has_profile ? "" : " A Bluesky identity is also created and registered for you, publicly and permanently."),
            (btn) => doAction("/widget/api/link_profile", {}, btn)
          )),
        ]),
      ]));
    }
  }

  // -- Admin -----------------------------------------------------------------

  function renderAdminTab(app) {
    app.appendChild(el("div", { class: "row" }, [
      toggleButton("\u{1FAAA}", "Identities", adminSubTab === "identities", () => { adminSubTab = "identities"; render(); }),
      toggleButton("\u{1F6AA}", "Rooms", adminSubTab === "rooms", () => { adminSubTab = "rooms"; render(); }),
      toggleButton("\u{2699}\u{FE0F}", "Settings", adminSubTab === "settings", () => { adminSubTab = "settings"; render(); }),
    ]));
    if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminIdentitiesSubTab(app);
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "text", placeholder: "Filter by handle, owner, DID…" });
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);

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
        const badgeRow = [el("span", { class: "badge", text: "profile" })];
        if (!it.registered) {
          badgeRow.push(el("span", { class: "badge", style: "background:var(--hover);color:var(--text);margin-left:4px;", text: "not registered" }));
        }
        if (!it.active) {
          badgeRow.push(el("span", { class: "badge", style: "background:var(--hover);color:var(--text);margin-left:4px;", text: "inactive" }));
        }
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { style: "flex:1;min-width:0;" }, [
            el("div", { style: "display:flex;align-items:center;gap:4px;flex-wrap:wrap;" }, badgeRow.concat([
              el("span", { style: "font-weight:600;word-break:break-all;", text: "@" + it.handle }),
            ])),
            el("div", { class: "muted", style: "font-size:12px;margin-top:2px;word-break:break-all;",
              text: "owner: " + it.owner_matrix_id + " · " + it.did + (it.room_id ? " · room: " + it.room_id : " · no Profile Room") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "card" }, [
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

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "text", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = el("select", { style: "font:inherit;font-size:13px;border:1px solid var(--border);background:var(--bg);color:var(--text);border-radius:var(--radius-inner);padding:8px 10px;" },
      [el("option", { value: "all", text: "All kinds" })]);
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);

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
          el("div", { style: "flex:1;min-width:0;" }, [
            el("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap;" }, [
              el("span", { class: "badge", text: it.kind }),
              el("span", { style: "font-weight:600;word-break:break-all;", text: it.room_id }),
            ]),
            el("div", { class: "muted", style: "font-size:12px;margin-top:2px;word-break:break-all;",
              text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "shared, no single owner") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", { class: "muted", text: "Loading…" });
    app.appendChild(el("div", { class: "card" }, [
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
      backstageBody.appendChild(el("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" }, [
        el("span", { style: "font-weight:600;word-break:break-all;", text: data.room_id || "(not created yet)" }),
        plainButton("", "Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge manages, and what it stands for on Bluesky." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kinds.forEach((k) => kindSelect.appendChild(el("option", { value: k, text: k })));
      kindSelect.addEventListener("change", renderList);
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    let allItems = [];
    const selectStyle = "font:inherit;font-size:13px;border:1px solid var(--border);background:var(--bg);color:var(--text);border-radius:var(--radius-inner);padding:8px 10px;";
    const filterInput = el("input", { type: "text", placeholder: "Filter by key, label, description…" });
    const sectionSelect = el("select", { style: selectStyle }, [el("option", { value: "all", text: "All sections" })]);
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "muted", style: "display:none;margin-top:4px;" });
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "muted", style: "font-size:12px;", text: "\u{1F512} Set in config.yaml, not shown here." });
      }
      if (item.type === "bool") {
        return el("input", Object.assign({ type: "checkbox" }, item.value ? { checked: "checked" } : {}, item.editable ? {} : { disabled: "disabled" }));
      }
      if (item.type === "enum") {
        return el("select", Object.assign({ style: selectStyle }, item.editable ? {} : { disabled: "disabled" }),
          (item.enum_choices || []).map((choice) =>
            el("option", Object.assign({ value: choice, text: choice }, choice === item.value ? { selected: "selected" } : {}))));
      }
      if (item.type === "list_str") {
        return el("textarea", Object.assign(
          {
            rows: "3",
            style: "width:100%;font:inherit;font-size:13px;border:1px solid var(--border);background:var(--bg);color:var(--text);border-radius:var(--radius-inner);padding:8px 10px;",
          },
          item.editable ? {} : { disabled: "disabled" },
          { text: (item.value || []).join("\n") },
        ));
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.checked;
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
        const badges = [el("span", { class: "badge", text: it.section })];
        if (it.sensitive) {
          badges.push(el("span", { class: "badge", style: "background:var(--hover);color:var(--text);margin-left:4px;", text: "secret" }));
        } else if (!it.editable) {
          badges.push(el("span", { class: "badge", style: "background:var(--hover);color:var(--text);margin-left:4px;", text: "config.yaml only" }));
        } else {
          badges.push(el("span", {
            class: "badge", style: "background:var(--hover);color:var(--text);margin-left:4px;",
            text: it.source === "database" ? "database override" : "config.yaml",
          }));
        }

        const actions = [];
        if (it.editable) {
          actions.push(primaryButton("\u{1F4BE}", "Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.target).then(loadSettings);
          }));
          if (it.source === "database") {
            actions.push(plainButton("\u{21A9}\u{FE0F}", "Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.target).then(loadSettings)));
          }
        }

        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { style: "flex:1;min-width:0;" }, [
            el("div", { style: "display:flex;align-items:center;gap:4px;flex-wrap:wrap;" }, badges.concat([
              el("span", { style: "font-weight:600;word-break:break-all;margin-left:4px;", text: it.label }),
            ])),
            el("div", { class: "muted", style: "font-size:11px;margin-top:2px;word-break:break-all;font-family:monospace;", text: it.key }),
            el("div", { class: "muted", style: "font-size:12px;margin-top:2px;", text: it.description }),
            el("div", { style: "margin-top:6px;max-width:320px;" }, [control]),
          ]),
          el("div", { class: "row" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.style.display = data.overrides_enabled ? "none" : "";
        banner.textContent = data.overrides_enabled ? "" :
          "Database setting overrides are disabled for this deployment (bridge.allow_db_setting_overrides: false). Every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.innerHTML = "";
        sectionSelect.appendChild(el("option", { value: "all", text: "All sections" }));
        sections.forEach((s) => sectionSelect.appendChild(el("option", { value: s, text: s })));
        sectionSelect.addEventListener("change", renderList);
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  function primaryButton(icon, title, handler) {
    return el("button", { class: "primary", onclick: handler, title: title, "aria-label": title, text: title });
  }
  function plainButton(icon, title, handler) {
    return el("button", { onclick: handler, title: title, "aria-label": title, text: title });
  }
  function dangerButton(icon, title, handler) {
    return el("button", { class: "danger", onclick: handler, title: title, "aria-label": title, text: title });
  }
  function toggleButton(icon, title, on, handler) {
    return el("button", { class: on ? "toggle-on" : "", onclick: handler, title: title, "aria-label": title, text: title });
  }

  function withConfirm(message, run) {
    return (e) => {
      const btn = e.target;
      if (btn.dataset.confirmPending === "1") return;
      btn.dataset.confirmPending = "1";
      btn.disabled = true;
      const row = el("div", { class: "confirm-row" }, [
        el("span", { class: "muted", text: message }),
        dangerButton("\u{2713}", "Yes", () => {
          row.remove();
          Promise.resolve(run(btn)).finally(() => { delete btn.dataset.confirmPending; });
        }),
        plainButton("\u{2715}", "Cancel", () => {
          row.remove();
          btn.disabled = false;
          delete btn.dataset.confirmPending;
        }),
      ]);
      btn.insertAdjacentElement("afterend", row);
    };
  }

  async function loadContext() {
    ctx = await api("/widget/api/context?room_id=" + encodeURIComponent(roomId));
    await loadIdentityState();
    render();
  }

  let startGeneration = 0;

  function showConnectErrorState(message) {
    const app = document.getElementById("app");
    app.innerHTML = "";
    app.appendChild(el("div", { class: "card" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: message }),
      el("div", { class: "row" }, [primaryButton("\u{1F504}", "Retry", () => start())]),
    ]));
  }

  function showConnectingState() {
    const app = document.getElementById("app");
    app.innerHTML = "";
    const cancelBtn = plainButton("\u{2715}", "Cancel", () => {
      startGeneration++;
      showConnectErrorState("Cancelled.");
    });
    cancelBtn.style.display = "none";
    app.appendChild(el("div", { class: "spinner" }, [
      el("div", { text: "Connecting…" }),
      el("div", { style: "margin-top:12px" }, [cancelBtn]),
    ]));
    setTimeout(() => { cancelBtn.style.display = ""; }, 3000);
  }

  async function start() {
    const myGeneration = ++startGeneration;
    showConnectingState();
    try {
      if (!roomId) throw new Error("Open this from a Matrix room's widget panel.");
      const creds = await getOpenIdToken();
      if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
      const session = await api("/widget/api/session", {
        method: "POST",
        body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
      });
      if (myGeneration !== startGeneration) return;
      sessionId = session.session_id;
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      showConnectErrorState(e.message);
    }
  }

  (function initScrollTopButton() {
    const btn = document.getElementById("scroll-top-btn");
    if (!btn) return;
    btn.addEventListener("click", () => window.scrollTo({ top: 0, behavior: "smooth" }));
    window.addEventListener("scroll", () => {
      btn.classList.toggle("visible", window.scrollY > 300);
    });
  })();

  (function initMobileMenuButton() {
    const btn = document.getElementById("mobile-menu-btn");
    if (!btn) return;
    btn.addEventListener("click", () => { mobileMenuOpen = true; render(); });
  })();

  start();
})();
</script>
</body>
</html>
"""
