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
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response

from bridge.additional_domains import is_local_server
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
from bridge.inviting import invite_into_bridge_room
from bridge.global_profile_sync import GLOBAL_BANNER_FIELD, global_profile, sibling_bots_beside
from bridge import new_profile as new_profile_flow
from bridge.post_mirroring import import_post
from bridge.handle_provisioning import domain_handle_problem, matrix_name_problem, matrix_user_exists
from bridge.profile_sync import sync_profile_record
from bridge.spaces import add_room_to_space, replace_user_space
from bridge.synapse_client import SynapseError
from bridge.third_party import (
    GRANT_TIERS,
    MATRIX_ONLY,
    MATRIX_ONLY_REFUSAL,
    is_local_user,
    is_matrix_only,
    local_servers_text,
    may_use_bridge,
)
from bridge import widget_outsiders, widget_prefs
from bridge.widget_answers import AnsweringRoute, asked_by, needs_room, room_in
from bridge.widget_limits import limit
from bridge.widget_page import HLS_FILE as _HLS_FILE, PAGE as _PAGE
from bridge.widget_ui import API_MIN, API_VERSION, add_bundle_routes, font_response

logger = logging.getLogger(__name__)

# Reading, signing in to one's own Bluesky account and keeping the browse
# list are for anyone who may open the widget.
_OPEN_TO_ALL = ("/widget/api/session", "/widget/api/browse/", "/widget/api/known/", "/widget/api/direct_login/", "/widget/api/prefs")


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
    raise HTTPException(403, f"This is only for users of {local_servers_text(request.app.state.config)}.")


# About the room they name, which the user chose.
_ROOM_ACTIONS = frozenset(f"/widget/api/{name}" for name in (
    "replace_room", "backfill", "link_profile", "unlink_profile", "delete_profile",
))


async def require_room(request: Request) -> None:
    await needs_room(request, _ROOM_ACTIONS)


router = APIRouter(dependencies=[Depends(require_local_user), Depends(require_room)], route_class=AnsweringRoute)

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
    # Any name of this homeserver (bridge.additional_domains) is checked
    # with the homeserver itself, as the primary one is.
    outsider = not is_local_server(config, server_name)
    if not outsider:
        server = server_name.lower()
        host = None if server == config.synapse.server_name.lower() else server
        user = await request.app.state.synapse.verify_openid_token(access_token, host=host)
        if user is None or not is_local_user(config, user):
            raise HTTPException(403, "Could not verify who you are with the homeserver.")
    elif config.bridge.widget_other_homeservers:
        user = await widget_outsiders.verify(request, server_name, access_token)
        # Someone with a full grant is a user of the bridge like a local
        # one; a matrix-only one gets an outsider's read-only session.
        outsider = not await may_use_bridge(request.app, user)
    else:
        raise HTTPException(403, f"This widget only works for accounts on {local_servers_text(config)}.")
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


async def _domain_handle_offer(app: Any, user: str) -> str | None:
    """``user``'s domain, if they may take it itself as a handle
    (``handles.domain_handles``) and nobody holds it yet."""
    policy = app.state.handle_policy
    label = policy.requested_label(user, policy.user_domain(user))
    if label is None or policy.namespace_problem(user, label) is not None:
        return None
    if await app.state.repository.get_handle_claim(label) is not None:
        return None
    if await domain_handle_problem(app, user) is not None:
        return None
    return policy.handle_for_label(label)


async def _default_profile(request: Request, user: str, own: Any) -> dict[str, Any]:
    """What "create profile" would give the user, and whether they may
    (``access``: "eligible", "matrix-only" or "none"; ``problem``: why it
    would be refused, for a matrix-only user the shared notice)."""
    app = request.app
    localpart, _, server = user.removeprefix("@").partition(":")
    local = await may_use_bridge(app, user)
    problem = None
    domain_handle = None
    if own is not None:
        handle = app.state.pds.handle_of(own)
    elif local:
        # As claim_handle_for_user decides, short of reaching the hostname.
        policy = app.state.handle_policy
        label = policy.default_label(user)
        claim = await app.state.repository.get_handle_claim(label)
        if claim is None or claim.matrix_user_id != user:
            rejection = policy.namespace_problem(user, label) or policy.check(label, user)
            if rejection is None and claim is None:
                rejection = await matrix_name_problem(
                    policy, matrix_user_exists(app.state.synapse), matrix_user_id=user, label=label
                )
            if rejection is not None:
                problem = rejection.message
            elif claim is not None:
                problem = f"'{policy.handle_for_label(label)}' is already another user's handle."
        handle = policy.handle_for_label(label)
        domain_handle = await _domain_handle_offer(app, user)
    else:
        handle = f"{label_for_localpart(localpart)}.{server}"
    matrix = None
    if local:
        try:
            matrix = await global_profile(app, user)
        except SynapseError:
            matrix = {"display_name": None, "avatar_mxc": None, "banner_mxc": None}
    access = "eligible" if local else "none"
    if not local and await is_matrix_only(app, user):
        access, problem = MATRIX_ONLY, MATRIX_ONLY_REFUSAL
    link_bot = await new_profile_flow.link_bot(app, user)
    return {
        "access": access, "handle": f"@{handle}", "problem": problem, "custom": local,
        # Their domain itself, when they may take it as a handle and nobody has.
        "domain_handle": domain_handle,
        "display_name": (matrix or {}).get("display_name") or localpart,
        # The combined Create Profile (bridge.new_profile): the global
        # profile it starts from, and the bot to invite into a room to adopt.
        "matrix": matrix,
        "link_bot": link_bot,
        # Other bridges' bots (appservice.other_bot_users) this bridge
        # trusts to raise its power level in a shared Profile Room: of each
        # bridge, its bot on link_bot's server name when that one is listed.
        "sibling_bots": sibling_bots_beside(app.state.config, link_bot),
        "create_v2": True,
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
            # Where the post buttons' reposts go: the active identity's Profile Room.
            "profile_room": own.profile_room_id if own is not None and own.profile_room_id else None,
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


@router.post("/widget/api/new_profile")
async def widget_new_profile(request: Request) -> JSONResponse:
    """The combined Create Profile (see ``bridge.new_profile``): the
    identity and its Profile Room, new or adopted, in one call, or with
    ``dry_run`` only the checks. Refusals the user can fix answer 200 with
    ``ok`` false."""
    body = await _json(request)
    try:
        wanted = new_profile_flow.parse(body)
    except new_profile_flow.BadRequest as exc:
        raise HTTPException(400, str(exc)) from exc
    user = _session_user(request)
    try:
        answer = await new_profile_flow.new_profile(request, user, wanted)
    except SynapseError as exc:
        logger.warning("Create Profile for %s failed: %s", user, exc, exc_info=True)
        raise HTTPException(502, "The homeserver refused that. Try again.") from exc
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


@router.post("/widget/api/profile_sync_now")
async def widget_profile_sync_now(request: Request) -> JSONResponse:
    """Re-apply the stored profile values (and with sync on the global
    profile) to the caller's Profile Room now: after the page raised the
    bot's power, or to retry. ``room_id`` may name another of their
    identities' Profile Rooms."""
    body = await _json(request)
    user = _session_user(request)
    answer = await new_profile_flow.profile_sync_now(request.app, user, body.get("room_id") or "")
    return JSONResponse(answer, headers={"Cache-Control": "no-store"})


_UPLOAD_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@router.post("/widget/api/upload_image")
async def widget_upload_image(request: Request) -> JSONResponse:
    """Store an image (the raw body) on the homeserver for Create Profile's
    avatar and banner, when the page can't upload it itself. Uploaded as
    the bot: the appservice can't upload as a real user. Only for users of
    the bridge (``require_local_user``)."""
    _session_user(request)
    content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if content_type not in _UPLOAD_TYPES:
        raise HTTPException(415, "Only PNG, JPEG, GIF and WebP images can be uploaded.")
    declared = request.headers.get("content-length") or ""
    if declared.isdigit() and int(declared) > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "That image is larger than 10 MB.")
    data = bytearray()
    async for chunk in request.stream():
        data.extend(chunk)
        if len(data) > _MAX_UPLOAD_BYTES:
            raise HTTPException(413, "That image is larger than 10 MB.")
    if not data:
        raise HTTPException(400, "No image received")
    extension = content_type.split("/", 1)[1].replace("jpeg", "jpg")
    try:
        mxc = await request.app.state.synapse.upload_media(
            bytes(data), content_type, f"profile.{extension}", as_user_id=bot_mxid(request.app.state.config)
        )
    except SynapseError as exc:
        raise HTTPException(502, "The homeserver refused that image.") from exc
    return JSONResponse({"mxc": mxc})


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
    bot = bot_mxid(request.app.state.config)
    try:
        if kind == "notifications":
            # Already the right bot's own room.
            await request.app.state.synapse.invite_user(room_id, user, as_user_id=bot)
        else:
            await invite_into_bridge_room(request.app, room_id, user, bot)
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
    """What follows ``]allow``/``]disallow`` (or the revoke route) for this
    request. ``with_domain`` (``]allow``) also takes a ``tier`` (``full``,
    the default, or ``matrix-only``) and a ``domain``."""
    rule_type, value = body.get("rule_type"), body.get("value")
    if rule_type not in grants.RULE_TYPES or not isinstance(value, str) or not value.strip() or len(value.split()) > 1:
        raise HTTPException(400, f"rule_type must be one of {', '.join(grants.RULE_TYPES)}, and a value is required.")
    argument = f"{rule_type} {value.strip()}"
    tier = body.get("tier")
    if with_domain and tier is not None:
        if tier not in GRANT_TIERS:
            raise HTTPException(400, f"tier must be one of {', '.join(GRANT_TIERS)}.")
        argument += f" {tier}"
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


@router.post("/widget/api/admin/revoke")
async def widget_admin_revoke(request: Request) -> JSONResponse:
    """Deletes one grant row, whatever its tier (a ban too): the Access
    list's Revoke and Unban. Never bans, unlike ``disallow``."""
    await _admin(request)
    body = await _json(request)
    return await _dispatch(request, "", grants.handle_revoke, argument=_grant_argument(request, body, with_domain=False))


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
    bot = bot_mxid(request.app.state.config)
    try:
        if await request.app.state.repository.get_chat_room_for_room(room_id) is not None:
            # A chat room: its ghost and the bot invite, never a domain bot.
            await request.app.state.synapse.invite_user(room_id, user, as_user_id=bot)
        else:
            await invite_into_bridge_room(request.app, room_id, user, bot)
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


# -- kept for the user (bridge.widget_prefs) ------------------------------------------

_PREFS = frozenset(("feeds",))  # the feeds they added
_PREFS_KEY = "widget_prefs:{}"


@router.get("/widget/api/prefs")
async def get_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    kept = widget_prefs.load(await request.app.state.repository.get_value(_PREFS_KEY.format(user)))
    return JSONResponse(widget_prefs.answer(kept, _PREFS))


@router.put("/widget/api/prefs")
async def put_prefs(request: Request) -> JSONResponse:
    user = _session_user(request)
    repository = request.app.state.repository
    key = _PREFS_KEY.format(user)
    stored = await widget_prefs.change(request, widget_prefs.load(await repository.get_value(key)), _PREFS)
    if stored is None:
        await repository.delete_value(key)
    else:
        await repository.set_value(key, stored)
    return JSONResponse({"ok": True})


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


@router.get("/widget/api/my_banner")
async def my_banner(request: Request) -> Response:
    """The user's global Matrix banner (MSC4133 ``chat.commet.profile_banner``),
    for Create Profile to show."""
    user = _session_user(request)
    synapse = request.app.state.synapse
    try:
        mxc = str((await synapse.get_profile(user)).get(GLOBAL_BANNER_FIELD) or "")
        download = await synapse.download_media(mxc) if mxc.startswith("mxc://") else None
    except SynapseError:
        download = None
    if download is None or download.content_type.split(";", 1)[0].strip().lower() not in _AVATAR_TYPES:
        raise HTTPException(404, "No banner")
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


# What a bundled copy's loader gets the current page from (config.json "live").
add_bundle_routes(router, _PAGE, "atproto")
