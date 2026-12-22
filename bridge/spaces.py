"""Per-Matrix-user space (``m.space``) that organizes every room this
bridge manages for them: their Profile Room, their notifications room, and
every Remote User Room they're in (accounts they follow, or whose posts
they imported).

One space per Matrix user, created the first time they end up in any
bridge-managed room. The bot is its creator (the user's domain bot when
they have one, see ``bridge.domain_bots.bot_for_user``) and the user sits one level
below (99), the same as in a Profile Room, so the bot can always re-invite
them.

Membership is kept in sync reactively from ``bridge.membership``: joining
a bridge-managed room adds it to the space; leaving a Remote User Room
removes it again. A Profile Room or notifications room is never removed.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI

from bridge.domain_bots import bot_for_user, create_room_as
from bridge.inviting import invite_after_creation, split_creation_invites
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

_SPACE_ROOM_TYPE = "m.space"

# m.space.child's `order`: a child with one sorts before every child
# without. These keep the Profile Room and notifications room pinned, in
# that order, above the unordered rooms of followed accounts.
PROFILE_ROOM_SPACE_ORDER = "0"
NOTIFICATIONS_ROOM_SPACE_ORDER = "1"


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


async def ensure_user_space(app: FastAPI, matrix_user_id: str) -> str | None:
    """Get-or-create ``matrix_user_id``'s space. Returns its room ID, or
    ``None`` if it couldn't be created -- best-effort, like the rest of
    the bridge's room bookkeeping."""
    repository = app.state.repository
    existing = await repository.get_user_space(matrix_user_id)
    if existing is not None:
        return existing
    config = app.state.config
    creator = await bot_for_user(app, matrix_user_id)
    # A user an additional domain's bot invites (see bridge.inviting) is
    # invited once the space exists.
    invite_now, invite_later = await split_creation_invites(app, creator, [matrix_user_id])
    try:
        space_room_id = await create_room_as(
            app,
            creator,
            name=config.bridge.space_name,
            invite=invite_now,
            avatar_mxc=config.bridge.space_avatar_mxc or config.appservice.bot_avatar_mxc,
            room_type=_SPACE_ROOM_TYPE,
            power_level_users={matrix_user_id: 99},
        )
    except SynapseError:
        logger.warning("Could not create space for %s", matrix_user_id, exc_info=True)
        return None
    await repository.set_user_space(matrix_user_id, space_room_id)
    logger.info("Created space %s for %s", space_room_id, matrix_user_id)
    await invite_after_creation(app, space_room_id, invite_later, creator)
    return space_room_id


async def _set_space_child(
    app: FastAPI, *, space_room_id: str, child_room_id: str, add: bool, order: str | None = None
) -> None:
    """Add or remove a space child. Per the spec an ``m.space.child`` with
    no ``via`` means "not a child", so removal is overwriting it with
    empty content."""
    synapse = app.state.synapse
    bot = _bot(app)
    via = [app.state.config.synapse.server_name]
    content: dict = {}
    if add:
        content = {"via": via}
        if order is not None:
            content["order"] = order
    try:
        await synapse.send_state_event(
            space_room_id, "m.space.child", content, as_user_id=bot, state_key=child_room_id
        )
    except SynapseError:
        logger.info("Could not update %s in space %s", child_room_id, space_room_id, exc_info=True)
        return
    if not add:
        return
    # The child's own pointer back to its space, which some clients use
    # for breadcrumbs. Not what makes it appear in the space.
    try:
        await synapse.send_state_event(
            child_room_id, "m.space.parent", {"via": via, "canonical": True}, as_user_id=bot, state_key=space_room_id
        )
    except SynapseError:
        logger.info("Could not set m.space.parent on %s", child_room_id, exc_info=True)


async def add_room_to_space(
    app: FastAPI, matrix_user_id: str, child_room_id: str, *, order: str | None = None
) -> None:
    """Add ``child_room_id`` to ``matrix_user_id``'s space, creating the
    space first if needed. Idempotent."""
    space_room_id = await ensure_user_space(app, matrix_user_id)
    if space_room_id is not None:
        await _set_space_child(app, space_room_id=space_room_id, child_room_id=child_room_id, add=True, order=order)


async def remove_room_from_space(app: FastAPI, matrix_user_id: str, child_room_id: str) -> None:
    """Remove ``child_room_id`` from ``matrix_user_id``'s space. A no-op
    if they have no space."""
    space_room_id = await app.state.repository.get_user_space(matrix_user_id)
    if space_room_id is not None:
        await _set_space_child(app, space_room_id=space_room_id, child_room_id=child_room_id, add=False)


async def replace_user_space(app: FastAPI, matrix_user_id: str) -> str:
    """Give ``matrix_user_id`` a fresh space in place of the one they have:
    made as ``ensure_user_space`` makes one, holding every room the old one
    held (in the same order), with the old one emptied and tombstoned to
    point at it. Returns the new space's room ID; raises ``SynapseError``
    if it can't be made, and ``LookupError`` if they have no space yet."""
    repository = app.state.repository
    synapse = app.state.synapse
    config = app.state.config
    bot = _bot(app)
    old_space = await repository.get_user_space(matrix_user_id)
    if old_space is None:
        raise LookupError("no space yet")
    try:
        state = await synapse.get_full_state(old_space, as_user_id=bot)
    except SynapseError:
        logger.info("Could not read the old space %s", old_space, exc_info=True)
        state = []
    children = {
        e["state_key"]: e.get("content") or {}
        for e in state
        if e.get("type") == "m.space.child" and (e.get("content") or {}).get("via")
    }
    predecessor = {"room_id": old_space}
    try:
        last = await synapse.get_last_event_id(old_space, as_user_id=bot)
        if last:
            predecessor["event_id"] = last
    except SynapseError:
        pass
    # Made by the user's domain bot when they have one, even if the old
    # space was the primary bot's (the old one is still retired as "the
    # bot", which acts as whichever bot runs it).
    creator = await bot_for_user(app, matrix_user_id)
    invite_now, invite_later = await split_creation_invites(app, creator, [matrix_user_id])
    new_space = await create_room_as(
        app,
        creator,
        name=config.bridge.space_name,
        invite=invite_now,
        avatar_mxc=config.bridge.space_avatar_mxc or config.appservice.bot_avatar_mxc,
        room_type=_SPACE_ROOM_TYPE,
        power_level_users={matrix_user_id: 99},
        predecessor=predecessor,
    )
    await repository.set_user_space(matrix_user_id, new_space)
    await invite_after_creation(app, new_space, invite_later, creator)
    for child, content in children.items():
        await _set_space_child(app, space_room_id=new_space, child_room_id=child, add=True, order=content.get("order"))
        await _set_space_child(app, space_room_id=old_space, child_room_id=child, add=False)
    try:
        await synapse.send_state_event(
            old_space, "m.room.tombstone", {"body": "This space has been replaced.", "replacement_room": new_space}, as_user_id=bot
        )
    except SynapseError:
        logger.info("Could not tombstone the old space %s", old_space, exc_info=True)
    logger.info("Replaced space %s with %s for %s", old_space, new_space, matrix_user_id)
    return new_space
