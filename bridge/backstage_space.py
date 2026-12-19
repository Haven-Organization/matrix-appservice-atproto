"""The bridge's one "backstage" space, which every ghost joins once when
``bridge.backstage_space_enabled`` is on.

Ported from matrix-appservice-activitypub and matrix-appservice-nostr.
Rooms ghosts are brought into (Remote User Rooms, and local users' Profile
Rooms when a ghost replies there) get a ``restricted``/``knock_restricted``
join rule (MSC3083/MSC3787) that allows members of this space in. A ghost
that is already a member can then join with a single ``join`` event,
instead of an ``invite`` from the bot plus its own ``join``.

The room's live ``m.room.join_rules`` is the only record of whether it was
converted, so nothing is tracked per room. New Remote User Rooms are
created with the rule; any other room is converted lazily the first time a
ghost needs in (``ensure_ghost_access``). If the bridge isn't allowed to
change a room's join rules, or a self-join is still refused, the caller's
old invite flow runs as before. Chat rooms, notifications rooms and users'
spaces never have ghosts brought in through here, so they keep their
invite-only rules.

Additional domains' bots join the space too (``join_domain_bots_to_backstage_space``),
so they can get into those rooms the same way to invite their own users.

The space's room ID is kept in the bot's own Matrix account data rather
than the bridge database, since it is Matrix state the bridge can read
back at any time.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from fastapi import FastAPI

from bridge.domain_bots import domain_bots
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

BACKSTAGE_SPACE_NAME = "Bridge Ghosts"
ACCOUNT_DATA_TYPE = "software.haven.atproto.backstage_space"
_SPACE_ROOM_TYPE = "m.space"
_RESTRICTABLE_JOIN_RULES = ("restricted", "knock_restricted")
_UPGRADES = {"invite": "restricted", "knock": "knock_restricted"}


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _enabled(app: FastAPI) -> bool:
    return bool(app.state.config.bridge.backstage_space_enabled)


def _condition(space_room_id: str) -> dict[str, Any]:
    return {"type": "m.room_membership", "room_id": space_room_id}


async def ensure_backstage_space(app: FastAPI) -> str | None:
    """Get or create the backstage space. Returns its room ID, or None if it
    couldn't be created (best-effort, like ``bridge.spaces``). Doesn't check
    ``backstage_space_enabled`` itself, so the backfill script can use it."""
    cached = getattr(app.state, "backstage_space_id", None)
    if cached:
        return cached
    synapse = app.state.synapse
    config = app.state.config
    bot = _bot(app)
    try:
        stored = await synapse.get_account_data(bot, ACCOUNT_DATA_TYPE)
    except SynapseError:
        logger.warning("Could not read the backstage space's room ID", exc_info=True)
        return None
    space_room_id = (stored or {}).get("room_id")
    if not space_room_id:
        try:
            space_room_id = await synapse.create_room(
                as_user_id=bot,
                name=BACKSTAGE_SPACE_NAME,
                room_type=_SPACE_ROOM_TYPE,
                avatar_mxc=config.bridge.space_avatar_mxc or config.appservice.bot_avatar_mxc,
                history_visibility="shared",
            )
            await synapse.set_account_data(bot, ACCOUNT_DATA_TYPE, {"room_id": space_room_id})
        except SynapseError:
            logger.warning("Could not create the backstage space", exc_info=True)
            return None
        logger.info("Created backstage space %s", space_room_id)
    app.state.backstage_space_id = space_room_id
    return space_room_id


async def open_backstage_space_publicly(app: FastAPI, space_room_id: str) -> str:
    """Set the space's join rule to ``public`` for the backfill script's
    ``--public-join`` window, returning the rule to restore afterwards."""
    synapse = app.state.synapse
    bot = _bot(app)
    current = await synapse.get_room_state(space_room_id, "m.room.join_rules", as_user_id=bot)
    previous = (current or {}).get("join_rule") or "invite"
    await synapse.send_state_event(space_room_id, "m.room.join_rules", {"join_rule": "public"}, as_user_id=bot)
    return previous


async def close_backstage_space(app: FastAPI, space_room_id: str, join_rule: str) -> None:
    """Restore the space's join rule after ``open_backstage_space_publicly``."""
    await app.state.synapse.send_state_event(
        space_room_id, "m.room.join_rules", {"join_rule": join_rule}, as_user_id=_bot(app)
    )


# Joining the backstage space: once per ghost, and with thousands of
# members the homeserver can take longer than an ordinary request's
# timeout. A timeout only means invites instead of plain joins for that
# ghost, never a failure of what it was being made for (as in
# matrix-appservice-activitypub).
SPACE_JOIN_TIMEOUT = 60.0


async def join_ghost_to_backstage_space(app: FastAPI, ghost: str) -> bool:
    """Make ``ghost`` (or an additional domain's bot) a member of the backstage space (the bot invites, the
    ghost joins; paid once per ghost rather than once per room). Safe to
    repeat. Returns whether the ghost is a member afterwards; False also
    when the feature is off."""
    if not _enabled(app):
        return False
    space_room_id = await ensure_backstage_space(app)
    if space_room_id is None:
        return False
    synapse = app.state.synapse
    try:
        await synapse.join_room(space_room_id, as_user_id=ghost, timeout=SPACE_JOIN_TIMEOUT)
        return True
    except SynapseError:
        pass  # not invited yet
    except httpx.HTTPError:
        logger.warning("Could not add %s to the backstage space", ghost, exc_info=True)
        return False
    try:
        await synapse.invite_user(space_room_id, ghost, as_user_id=_bot(app))
        await synapse.join_room(space_room_id, as_user_id=ghost, timeout=SPACE_JOIN_TIMEOUT)
    except (SynapseError, httpx.HTTPError):
        logger.warning("Could not add %s to the backstage space", ghost, exc_info=True)
        return False
    return True


async def join_domain_bots_to_backstage_space(app: FastAPI) -> int:
    """Make every additional domain's bot (``bridge.domain_bots``) a member
    of the backstage space, as each ghost is, so it can join the bridge's
    rooms without an invite when it has to invite its own users there (see
    ``bridge.inviting``). Run at startup and when the feature is switched
    on. Safe to repeat. Returns how many are members afterwards."""
    if not _enabled(app):
        return 0
    joined = 0
    for bot in domain_bots(app.state.config):
        if await join_ghost_to_backstage_space(app, bot):
            joined += 1
    return joined


async def creation_join_rule(app: FastAPI, join_rule: str) -> tuple[str, list[dict[str, Any]] | None]:
    """The join rule (and ``allow`` list) to create a ghost room with, given
    the configured one: ``invite``/``knock`` become ``restricted``/
    ``knock_restricted`` on the backstage space when the feature is on and
    the space exists. Anything else (``public``) is returned unchanged."""
    if not _enabled(app) or join_rule not in _UPGRADES:
        return join_rule, None
    space_room_id = await ensure_backstage_space(app)
    if space_room_id is None:
        return join_rule, None
    return _UPGRADES[join_rule], [_condition(space_room_id)]


async def maybe_fast_join_ghost(app: FastAPI, *, room_id: str, ghost: str) -> bool:
    """Try to join ``ghost`` to ``room_id`` without an invite. True on
    success (the caller must not also invite). False if the feature is off
    or the join was refused (``M_FORBIDDEN``: the room isn't converted, or
    the ghost isn't in the space yet); the caller's invite is then the
    right fallback. Any other error is raised."""
    if not _enabled(app):
        return False
    try:
        await app.state.synapse.join_room(room_id, as_user_id=ghost)
    except SynapseError as exc:
        if exc.errcode != "M_FORBIDDEN":
            raise
        return False
    return True


async def maybe_upgrade_join_rule(app: FastAPI, room_id: str) -> bool:
    """Best-effort: add the backstage space to ``room_id``'s current join
    rule, read live (``invite`` to ``restricted``, ``knock`` to
    ``knock_restricted``, or appended to an existing ``restricted``/
    ``knock_restricted`` allow list, keeping what's there). A ``public``
    room is never touched. Returns whether the room ends up allowing the
    space; False when the feature is off, the space is missing, the room was
    left alone, or the bridge isn't allowed to change its join rules."""
    if not _enabled(app):
        return False
    space_room_id = await ensure_backstage_space(app)
    if space_room_id is None:
        return False
    synapse = app.state.synapse
    bot = _bot(app)
    try:
        current = await synapse.get_room_state(room_id, "m.room.join_rules", as_user_id=bot)
    except SynapseError:
        logger.debug("Could not read the join rules of %s", room_id, exc_info=True)
        return False
    condition = _condition(space_room_id)
    rule = (current or {}).get("join_rule")
    if rule in _RESTRICTABLE_JOIN_RULES:
        allow = list((current or {}).get("allow") or [])
        if condition in allow:
            return True
        allow.append(condition)
    elif rule in _UPGRADES:
        # Keep any allow list left over from a restricted form, so other
        # bridges' backstage spaces aren't dropped.
        allow = [c for c in (current or {}).get("allow") or [] if c != condition] + [condition]
        rule = _UPGRADES[rule]
    else:
        return False
    try:
        await synapse.send_state_event(room_id, "m.room.join_rules", {"join_rule": rule, "allow": allow}, as_user_id=bot)
    except SynapseError as exc:
        if exc.errcode != "M_FORBIDDEN":
            raise
        logger.info("Not allowed to point the join rules of %s at the backstage space; leaving them", room_id)
        return False
    return True


async def ensure_ghost_access(app: FastAPI, *, room_id: str, ghost: str) -> bool:
    """Get ``ghost`` into ``room_id`` without an invite if possible. Tries a
    plain join; if that's refused, does for this one room and ghost what the
    backfill script would (adds the ghost to the space, converts the room's
    join rule) and tries once more. True if the ghost is now joined (the
    caller must not also invite); False means the caller's invite flow
    should run as before. This is how rooms convert over time when the
    backfill script is never run."""
    if not _enabled(app):
        return False
    if await maybe_fast_join_ghost(app, room_id=room_id, ghost=ghost):
        return True
    await join_ghost_to_backstage_space(app, ghost)
    await maybe_upgrade_join_rule(app, room_id)
    return await maybe_fast_join_ghost(app, room_id=room_id, ghost=ghost)
