"""Reacting to people joining and leaving the rooms the bridge manages.

Joining keeps each user's space (``bridge.spaces``) in step with the rooms
they're actually in, and is when the orientation message for a new Profile
Room is sent. Leaving a Remote User Room unfollows that account and takes
the room back out of the space.
"""

from __future__ import annotations

import logging

from fastapi import Request

from bridge.commands import bot_mxid, is_bot_user
from bridge.domain_bots import forget_room, room_bot
from bridge.follows import unfollow
from bridge.inviting import invite_into_bridge_room
from bridge.notifications import NOTIFIED_EVENTS
from bridge.posters import poster_room_account
from bridge.spaces import (
    NOTIFICATIONS_ROOM_SPACE_ORDER,
    PROFILE_ROOM_SPACE_ORDER,
    add_room_to_space,
    remove_room_from_space,
)
from bridge.synapse_client import SynapseError
from bridge.third_party import is_local_user, may_enter_rooms, may_use_bridge

logger = logging.getLogger(__name__)


async def _welcome_to_profile_room(request: Request, *, room_id: str, joined_user: str) -> None:
    """Sent as an ordinary ``m.text``, not ``m.notice``: someone's first
    message in their brand new room should stand out, not be muted. A bold
    header and a real HTML list, with a ``-``-prefixed plain fallback."""
    config = request.app.state.config
    p = config.appservice.command_prefix
    space_name = config.bridge.space_name
    notifications_name = config.bridge.notifications_room_name
    space_room_id = await request.app.state.repository.get_user_space(joined_user)

    from bridge.profile_welcome import Welcome, welcome_content

    space_link = f"https://matrix.to/#/{space_room_id}?via={config.synapse.server_name}" if space_room_id else ""
    content = welcome_content(Welcome(
        place="Bluesky", network="Bluesky", browse="Bluesky", prefix=p,
        follow_example="handle.example.com", import_example="<bsky.app post link>",
        notified=NOTIFIED_EVENTS, notifications_name=notifications_name,
        banner_command=True, space_name=space_name, space_link=space_link,
    ))
    try:
        await request.app.state.synapse.send_message_event(room_id, content, as_user_id=bot_mxid(config))
    except SynapseError:
        logger.info("Could not send welcome message to %s", room_id, exc_info=True)


async def maybe_handle_knock(request: Request, event: dict) -> bool:
    """Returns True if this was someone knocking on a room the bridge
    manages, as in matrix-appservice-activitypub: a knock on any Remote
    User Room is let in (invited by the room's ghost, or for a user of an
    additional domain by that domain's bot, see ``bridge.inviting``), and a knock on a
    local user's Profile Room only if it is that user's own, or they may
    post there (``bridge.posters``, from any server). Letting
    someone in never follows the account for them -- only ``follow`` does
    that. Knocks from other homeservers are left for someone inside to
    answer, unless ``bridge.accept_federated_knocks`` is on or the knocker
    has a grant, ``matrix-only`` included (``bridge.third_party``)."""
    if event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") != "knock":
        return False
    room_id = event.get("room_id", "")
    knocker = event.get("state_key", "")
    config = request.app.state.config
    if not room_id or not knocker or is_bot_user(config, knocker):
        return False
    repository = request.app.state.repository
    if await poster_room_account(request.app, knocker, room_id) is not None:
        # Someone allowed to post as the room's identity, from any server.
        try:
            await invite_into_bridge_room(request.app, room_id, knocker, bot_mxid(config))
        except SynapseError:
            logger.warning("Could not let %s into %s", knocker, room_id, exc_info=True)
        return True
    if (
        not is_local_user(config, knocker)
        and not config.bridge.accept_federated_knocks
        and not await may_enter_rooms(request.app, knocker)
    ):
        return False
    remote = await repository.get_remote_account_for_room(room_id)
    if remote is not None:
        inviter = remote.ghost_user_id
    else:
        owner = await repository.get_account_for_profile_room(room_id)
        if owner is None or owner.matrix_user_id != knocker:
            return False
        inviter = bot_mxid(config)
    try:
        await invite_into_bridge_room(request.app, room_id, knocker, inviter)
    except SynapseError:
        logger.warning("Could not let %s into %s", knocker, room_id, exc_info=True)
    return True


async def maybe_handle_join(request: Request, event: dict) -> bool:
    """Returns True if this was a local user joining a room the bridge
    manages for them -- their Profile Room, their notifications room, or a
    Remote User Room -- handled by adding it to their space (created first
    if this is their first such room), plus the welcome message for their
    own Profile Room."""
    if event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") != "join":
        return False
    if ((event.get("unsigned") or {}).get("prev_content") or {}).get("membership") == "join":
        return False  # a profile change, not a join
    room_id = event.get("room_id", "")
    user = event.get("state_key", "")
    config = request.app.state.config
    if not room_id or not user or is_bot_user(config, user):
        return False
    app = request.app
    if not await may_use_bridge(app, user):
        return False

    repository = app.state.repository
    profile_account = await repository.get_account_for_profile_room(room_id)
    if profile_account is not None and profile_account.matrix_user_id == user:
        await add_room_to_space(app, user, room_id, order=PROFILE_ROOM_SPACE_ORDER)
        await _welcome_to_profile_room(request, room_id=room_id, joined_user=user)
        return True
    if user in await repository.get_notifications_room_owners(room_id):
        await add_room_to_space(app, user, room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER)
        return True
    if await repository.get_remote_account_for_room(room_id) is not None:
        await add_room_to_space(app, user, room_id)
        return True
    return False


async def maybe_handle_leave(request: Request, event: dict) -> bool:
    """Returns True if a local user left (or was removed from) a Remote
    User Room -- which unfollows that account for them and drops the room
    from their space: the room is where its posts arrive, so leaving it is
    saying they're no longer wanted."""
    if event.get("type") != "m.room.member":
        return False
    if (event.get("content") or {}).get("membership") not in ("leave", "ban"):
        return False
    user = event.get("state_key", "")
    config = request.app.state.config
    room_id = event.get("room_id", "")
    if user and room_bot(request.app, room_id) == user:
        # An additional domain's bot left (or was removed from) its room.
        await forget_room(request.app, room_id)
        return True
    if not user or is_bot_user(config, user):
        return False
    app = request.app
    repository = app.state.repository
    remote = await repository.get_remote_account_for_room(event.get("room_id", ""))
    if remote is None:
        return False
    await remove_room_from_space(app, user, remote.room_id)
    # Every identity of theirs: the room is where its posts reach them,
    # whichever of their identities follows it.
    for account in await repository.list_accounts_for_user(user):
        if await unfollow(app, account, remote.did):
            logger.info("%s left %s: %s unfollowed %s", user, remote.room_id, account.did, remote.handle)
    return True
