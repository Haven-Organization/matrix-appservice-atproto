"""Sends the bot's own notices about a user's account (new follower, like,
repost, reply, mention, quote) to a private room with the bot, rather than
into their Profile Room.

A Profile Room can have other Matrix users invited into it by its owner.
Notices dropped there would show every co-occupant who is interacting with
the owner -- a leak with no Bluesky-side equivalent. A room with just the
bot has no such audience.

One notifications room per Matrix user, created when they first set up
their identity so it is there waiting rather than arriving as a surprise
invite later. For a user of an additional domain with a bot of its own,
or of another homeserver whose grant puts their identities on that
domain, that bot creates it and is the one in it (see ``bridge.domain_bots``).
It is a direct message with the bot unless ``bridge.notifications_room_as_dm``
is off (see ``create_notifications_room``).

Every notification is an ordinary ``m.text`` message -- never ``m.notice``
(which clients render quietly, and default push rules never notify for).
Those about someone's interaction are sent only while the recipient's
preference for that kind is on (``notify_follows``, ``notify_likes``, ...;
``set`` or the widget's Settings > Notifications, all on by default), and
tag the recipient in ``m.mentions`` unless they turned off
``notification_mentions``, since only highlighted events reach clients'
Notifications panel. A muted room stays
muted: a per-room mute wins over the server's mention rule.
"""

from __future__ import annotations

import html
import logging
from typing import Any

from fastapi import FastAPI

from bridge.domain_bots import record_room, users_domain_bot
from bridge.room_widget import add_bridge_widget
from bridge.spaces import NOTIFICATIONS_ROOM_SPACE_ORDER, add_room_to_space
from bridge.synapse_client import SynapseError
from bridge.user_settings import get_setting

logger = logging.getLogger(__name__)

NOTIFIED_EVENTS = "new followers, likes, reposts, replies, mentions and quotes"
WELCOME_EXPLANATION = (
    f"I'll message you here whenever something happens on Bluesky that involves you: {NOTIFIED_EVENTS}. "
    "Stay in this room to keep receiving them."
)


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def can_encrypt(config: Any) -> bool:
    """Whether the bridge can read and send end-to-end encrypted messages
    (``bridge.encryption``, see ``bridge.e2ee``)."""
    return bool(getattr(getattr(config.bridge, "encryption", None), "enabled", False))


async def _is_encrypted(app: FastAPI, room_id: str, as_user_id: str) -> bool:
    """Whether ``room_id`` has ``m.room.encryption`` state. A failed check
    counts as unencrypted."""
    try:
        return await app.state.synapse.get_room_state(room_id, "m.room.encryption", as_user_id=as_user_id) is not None
    except SynapseError:
        logger.debug("Could not check encryption of %s", room_id, exc_info=True)
        return False


async def _discard_room(app: FastAPI, room_id: str, matrix_user_id: str, creator: str) -> None:
    """Withdraw the user's invite to a room just made, then leave and
    forget it. Best-effort."""
    synapse = app.state.synapse
    try:
        await synapse.kick_user(room_id, matrix_user_id, as_user_id=creator)
    except SynapseError:
        logger.debug("Could not withdraw the invite to %s", room_id, exc_info=True)
    try:
        await synapse.leave_room(room_id, as_user_id=creator)
        await synapse.forget_room(room_id, as_user_id=creator)
    except SynapseError:
        logger.info("Could not leave and forget %s", room_id, exc_info=True)


async def create_notifications_room(
    app: FastAPI, matrix_user_id: str, creator: str, *, predecessor: dict[str, str] | None = None
) -> str:
    """Create the user's notifications room as ``creator``, inviting them.
    With ``bridge.notifications_room_as_dm`` it is a direct message (a DM
    invite, trusted_private_chat); otherwise an ordinary private room. A
    homeserver can force encryption on new DMs: if this one came out
    encrypted and the bridge can't encrypt, it is discarded and an ordinary
    room made instead. Shared with replacing the room. Raises
    ``SynapseError`` if no room could be made."""
    config = app.state.config

    async def _create(as_dm: bool) -> str:
        return await app.state.synapse.create_room(
            as_user_id=creator,
            name=config.bridge.notifications_room_name,
            invite=[matrix_user_id],
            is_direct=as_dm,
            preset="trusted_private_chat" if as_dm else "private_chat",
            avatar_mxc=config.bridge.notifications_room_avatar_mxc or config.appservice.bot_avatar_mxc,
            predecessor=predecessor,
        )

    as_dm = config.bridge.notifications_room_as_dm
    room_id = await _create(as_dm)
    if as_dm and not can_encrypt(config) and await _is_encrypted(app, room_id, creator):
        logger.info(
            "Notifications DM %s for %s came out encrypted; making an unencrypted room instead", room_id, matrix_user_id
        )
        await _discard_room(app, room_id, matrix_user_id, creator)
        room_id = await _create(False)
    return room_id


async def ensure_notifications_room(app: FastAPI, matrix_user_id: str) -> str | None:
    """Get-or-create the user's notifications room, inviting them into it
    and adding it to their space when it is created. Returns the room ID,
    or ``None`` if creation failed."""
    repository = app.state.repository
    existing = await repository.get_notifications_room(matrix_user_id)
    if existing is not None:
        return existing
    config = app.state.config
    creator = await users_domain_bot(app, matrix_user_id) or _bot(app)
    try:
        room_id = await create_notifications_room(app, matrix_user_id, creator)
    except SynapseError:
        logger.warning("Could not create notifications room for %s", matrix_user_id, exc_info=True)
        return None
    if creator != _bot(app):
        await record_room(app, room_id, creator)
    await repository.set_notifications_room(matrix_user_id, room_id)
    await add_bridge_widget(app, room_id, matrix_user_id)
    await add_room_to_space(app, matrix_user_id, room_id, order=NOTIFICATIONS_ROOM_SPACE_ORDER)
    name = config.bridge.notifications_room_name
    explanation = WELCOME_EXPLANATION
    # An ordinary message with a bold header: the first thing in a brand
    # new room should stand out, not be muted like a notice.
    await notify_user(
        app,
        matrix_user_id,
        {
            "msgtype": "m.text",
            "body": f"{name}\n{explanation}",
            "format": "org.matrix.custom.html",
            "formatted_body": f"<p><strong>{html.escape(name)}</strong></p><p>{html.escape(explanation)}</p>",
        },
    )
    logger.info("Created notifications room %s for %s", room_id, matrix_user_id)
    return room_id


async def notify_user(
    app: FastAPI, matrix_user_id: str, content: dict[str, Any], *, kind: str | None = None
) -> str | None:
    """Send ``content`` (a full message-event content dict) to the user's
    notifications room, creating it first if needed. ``kind`` (a
    ``notify_*`` preference key): it is about someone's interaction with
    them, so it is dropped while they have that kind off, and tags them
    (see the module docstring). Returns the event ID, or ``None`` if it
    wasn't sent: best-effort, never meant to block whatever triggered the
    notification."""
    repository = app.state.repository
    if kind is not None and not await get_setting(repository, matrix_user_id, kind):
        return None
    room_id = await ensure_notifications_room(app, matrix_user_id)
    if room_id is None:
        return None
    if kind is not None and await get_setting(repository, matrix_user_id, "notification_mentions"):
        content = {**content, "m.mentions": {"user_ids": [matrix_user_id]}}
    try:
        return await app.state.synapse.send_message_event(room_id, content, as_user_id=_bot(app))
    except SynapseError:
        logger.warning("Could not notify %s in %s", matrix_user_id, room_id, exc_info=True)
        return None
