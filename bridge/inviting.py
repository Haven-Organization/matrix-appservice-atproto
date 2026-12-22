"""Who invites a person into one of the bridge's rooms.

Ported from matrix-appservice-activitypub. A user of an additional domain
(``bridge.additional_domains``) talks to that domain's own bot (see
``bridge.domain_bots``), so an invite into a Profile Room, Remote User
Room, space and so on comes from that bot too, not from the primary bot
or a ghost of the primary server name. The domain bot is then only a
helper in that room: it joins (through the backstage space if it can,
otherwise on an invite from the bot or ghost already there), is raised to
exactly the room's invite level if it lacks it, invites, and stays. The
room is never recorded as the domain bot's (``domain_bots.record_room``),
so the primary bot keeps acting as itself there. A room a domain bot runs
(one it made for its user, see ``domain_bots.bot_for_user``) needs none
of this: that bot invites there as the bot of the room.

If anything on the domain bot's side fails, the invite goes out as it did
before, from the default inviter: nobody loses access.

Also here: keeping the ``invite`` power level of Profile Rooms and Remote
User Rooms in line with ``bridge.profile_room_invite_level`` and
``bridge.ghost_room_invite_level``. New rooms are made with it; an
existing room the bridge made is brought into line lazily, in the background, when a
person's membership in it changes (``maybe_resync_invite_level``), at most
once per room every ``RESYNC_COOLDOWN_SECONDS``.

Left alone on purpose: chat rooms (the ghost invites, so the invite is a
direct message with it), the backstage space's admin invite, the rooms
a domain bot runs already (its users' notifications room, Profile Room
and space) and rooms made by another homeserver.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI

from bridge.domain_bots import acting_bot, domain_bots, room_bot, users_domain_bot
from bridge.global_profile_sync import may_set, power_level
from bridge.synapse_client import SynapseError
from bridge.third_party import is_local_user, may_enter_rooms

logger = logging.getLogger(__name__)


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _server(mxid: str) -> str:
    """The raw server name of an MXID, never folded with the other names
    of the same homeserver."""
    return mxid.split(":", 1)[1].lower() if ":" in mxid else ""


async def inviter_for(app: FastAPI, default_inviter: str, invitee: str) -> str:
    """Who invites ``invitee`` where ``default_inviter`` would: the bot of
    the additional domain ``invitee`` belongs to (their server name, or the
    domain their grant puts them on), when that is a server name other
    than the default inviter's. Otherwise, and for anyone the bridge
    doesn't let into its rooms (``may_enter_rooms``: a ``matrix-only``
    grant counts), ``default_inviter``."""
    default_server = _server(default_inviter)
    if default_server == _server(invitee):
        return default_inviter
    bot = await users_domain_bot(app, invitee)
    if bot is None or _server(bot) == default_server:
        return default_inviter
    if not await may_enter_rooms(app, invitee):
        return default_inviter
    return bot


def _state_event(state: list[dict[str, Any]], event_type: str, state_key: str = "") -> dict[str, Any] | None:
    for event in state:
        if isinstance(event, dict) and event.get("type") == event_type and event.get("state_key") == state_key:
            return event
    return None


def _membership(state: list[dict[str, Any]], user_id: str) -> str | None:
    event = _state_event(state, "m.room.member", user_id)
    return ((event or {}).get("content") or {}).get("membership")


def invite_level(state: list[dict[str, Any]]) -> int | None:
    """The room's ``invite`` power level, read from its state (a missing
    key is 0). ``None`` when it has no power levels at all."""
    levels = _state_event(state, "m.room.power_levels")
    if levels is None:
        return None
    try:
        return int((levels.get("content") or {}).get("invite", 0))
    except (TypeError, ValueError):
        return 0


def power_setter(state: list[dict[str, Any]], candidates: list[str], *, at_least: int) -> str | None:
    """Of ``candidates``, the first joined member who may change the power
    levels and is at ``at_least`` or above (a room v12 creator always is)."""
    for user in dict.fromkeys(candidates):
        if _membership(state, user) != "join":
            continue
        if may_set(state, user, "m.room.power_levels") and power_level(state, user) >= at_least:
            return user
    return None


async def ensure_bot_can_invite(app: FastAPI, room_id: str, domain_bot: str, helper: str) -> bool:
    """Get ``domain_bot`` into ``room_id`` with the power to invite.

    ``helper`` is the bot or ghost already in the room with power. The
    domain bot first tries a plain join (a restricted join through the
    backstage space); if that is refused, ``helper`` invites it and it joins.
    Then, if its level is below the room's invite level, it is raised to
    exactly that level, by whoever of ``helper`` and the primary bot may.
    False on any failure, or for a room another homeserver made: the
    caller then invites as before."""
    synapse = app.state.synapse
    try:
        state = await synapse.get_full_state(room_id, as_user_id=helper)
    except SynapseError:
        logger.info("Could not read the state of %s to let %s invite", room_id, domain_bot, exc_info=True)
        return False
    create = _state_event(state, "m.room.create")
    if create is None or not is_local_user(app.state.config, str(create.get("sender") or "")):
        return False
    if _membership(state, domain_bot) != "join":
        try:
            await synapse.join_room(room_id, as_user_id=domain_bot)
        except SynapseError:
            try:
                await synapse.invite_user(room_id, domain_bot, as_user_id=helper)
                await synapse.join_room(room_id, as_user_id=domain_bot)
            except SynapseError:
                logger.info("Could not get %s into %s", domain_bot, room_id, exc_info=True)
                return False
    needed = invite_level(state)
    if needed is None or power_level(state, domain_bot) >= needed:
        return True
    setter = power_setter(state, [helper, _bot(app)], at_least=needed)
    if setter is None:
        logger.info("Nobody of the bridge may raise %s to the invite level in %s", domain_bot, room_id)
        return False
    levels = json.loads(json.dumps(_state_event(state, "m.room.power_levels").get("content") or {}))
    users = levels.get("users")
    if not isinstance(users, dict):
        users = levels["users"] = {}
    users[domain_bot] = needed
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", levels, as_user_id=setter)
    except SynapseError:
        logger.info("Could not raise %s to the invite level in %s", domain_bot, room_id, exc_info=True)
        return False
    return True


async def invite_into_bridge_room(
    app: FastAPI, room_id: str, invitee: str, default_inviter: str, *, helper: str | None = None
) -> None:
    """Invite ``invitee`` into one of the bridge's rooms, from the inviter
    ``inviter_for`` picks; on any failure on the domain bot's side, from
    ``default_inviter`` as before. ``helper``: who lets the domain bot in
    (``default_inviter`` if not given). Raises ``SynapseError`` if the
    default inviter's invite fails, as ``invite_user`` does."""
    synapse = app.state.synapse
    inviter = default_inviter
    if room_bot(app, room_id) is None:
        inviter = await inviter_for(app, default_inviter, invitee)
    if inviter != default_inviter:
        try:
            if await ensure_bot_can_invite(app, room_id, inviter, helper or default_inviter):
                await synapse.invite_user(room_id, invitee, as_user_id=inviter)
                return
        except SynapseError:
            logger.info("%s could not invite %s to %s; inviting as before", inviter, invitee, room_id, exc_info=True)
        except Exception:
            logger.warning("Letting %s invite %s to %s failed", inviter, invitee, room_id, exc_info=True)
    await synapse.invite_user(room_id, invitee, as_user_id=default_inviter)


async def split_creation_invites(app: FastAPI, creator: str, invitees: list[str]) -> tuple[list[str], list[str]]:
    """For a room ``creator`` is about to make: who to invite as part of
    creating it, and who to invite after it through
    ``invite_into_bridge_room`` (those a domain bot invites)."""
    now: list[str] = []
    later: list[str] = []
    for invitee in invitees:
        (later if await inviter_for(app, creator, invitee) != creator else now).append(invitee)
    return now, later


async def invite_after_creation(app: FastAPI, room_id: str, invitees: list[str], creator: str) -> None:
    """Invite those ``split_creation_invites`` left for after. Each one is
    best-effort, like the rest of the room's bookkeeping."""
    for invitee in invitees:
        try:
            await invite_into_bridge_room(app, room_id, invitee, creator)
        except SynapseError:
            logger.warning("Could not invite %s to %s", invitee, room_id, exc_info=True)


# The invite level of existing rooms

# A room is checked at most once in this long (kept in memory only), and
# at most this many rooms at a time.
RESYNC_COOLDOWN_SECONDS = 6 * 3600
RESYNC_CONCURRENCY = 2
_CHECKED_LIMIT = 10000


def _resync_state(app: FastAPI) -> SimpleNamespace:
    state = getattr(app.state, "invite_level_resync", None)
    if state is None:
        state = SimpleNamespace(checked={}, running=set(), semaphore=asyncio.Semaphore(RESYNC_CONCURRENCY))
        app.state.invite_level_resync = state
    return state


async def wanted_invite_level(app: FastAPI, room_id: str) -> tuple[int, list[str]] | None:
    """The invite level ``room_id`` should have and who of the bridge may
    set it there (the bot, and in a Remote User Room its ghost). ``None``
    for any room other than a Profile Room or Remote User Room."""
    repository = app.state.repository
    bridge = app.state.config.bridge
    if await repository.get_account_for_profile_room(room_id) is not None:
        return int(getattr(bridge, "profile_room_invite_level", 10)), [_bot(app)]
    remote = await repository.get_remote_account_for_room(room_id)
    if remote is not None:
        return int(getattr(bridge, "ghost_room_invite_level", 10)), [_bot(app), remote.ghost_user_id]
    return None


async def resync_invite_level(app: FastAPI, room_id: str) -> bool:
    """Set ``room_id``'s invite level to the setting for its kind, if it
    differs, keeping the rest of its power levels. Only rooms the bridge
    made (created by the bot); a room adopted as a Profile Room is never
    changed. The bridge's bots and
    ghost that invite there (a domain bot in the room included) are raised
    to the new level first if they are below it. In a room a domain bot
    runs (a Profile Room it made), that bot stands for the primary one.
    True if it was changed."""
    wanted = await wanted_invite_level(app, room_id)
    if wanted is None:
        return False
    level, setters = wanted
    bot = acting_bot(app, room_id)
    setters = [bot if setter == _bot(app) else setter for setter in setters]
    synapse = app.state.synapse
    state = await synapse.get_full_state(room_id, as_user_id=_bot(app))
    create = _state_event(state, "m.room.create")
    if create is None or create.get("sender") != bot:
        return False  # a room the bridge adopted or linked, not one it made
    current = invite_level(state)
    if current is None or current == level:
        return False
    keep_able = [*setters, *(bot for bot in domain_bots(app.state.config) if _membership(state, bot) == "join")]
    raised = {
        user: level
        for user in dict.fromkeys(keep_able)
        if _membership(state, user) == "join" and power_level(state, user) < level
    }
    setter = power_setter(state, setters, at_least=max(current, level))
    if setter is None:
        logger.info("Nobody of the bridge may change the invite level of %s", room_id)
        return False
    levels = json.loads(json.dumps(_state_event(state, "m.room.power_levels").get("content") or {}))
    levels["invite"] = level
    if raised:
        users = levels.get("users")
        if not isinstance(users, dict):
            users = levels["users"] = {}
        users.update(raised)
    await synapse.send_state_event(room_id, "m.room.power_levels", levels, as_user_id=setter)
    logger.info("Set the invite level of %s from %d to %d", room_id, current, level)
    return True


async def _resync_in_background(app: FastAPI, room_id: str, clock) -> None:
    progress = _resync_state(app)
    try:
        async with progress.semaphore:
            progress.checked[room_id] = clock()
            await resync_invite_level(app, room_id)
    except Exception:
        logger.warning("Could not bring the invite level of %s into line", room_id, exc_info=True)
    finally:
        progress.running.discard(room_id)


def maybe_resync_invite_level(app: FastAPI, event: dict[str, Any], *, clock=time.monotonic) -> bool:
    """A person's membership changed in a room: check that room's invite
    level in the background (``resync_invite_level``), unless it was
    checked in the last ``RESYNC_COOLDOWN_SECONDS`` or is being checked.
    Ghosts' and bots' membership changes are ignored. Never raises; True
    if a check was started."""
    try:
        from bridge.commands import is_bot_user  # bridge.commands imports this module

        if event.get("type") != "m.room.member":
            return False
        user = event.get("state_key") or ""
        room_id = event.get("room_id") or ""
        if not user or not room_id or is_bot_user(app.state.config, user):
            return False
        progress = _resync_state(app)
        now = clock()
        checked = progress.checked.get(room_id)
        if room_id in progress.running or (checked is not None and now - checked < RESYNC_COOLDOWN_SECONDS):
            return False
        if len(progress.checked) > _CHECKED_LIMIT:
            progress.checked = {
                room: at for room, at in progress.checked.items() if now - at < RESYNC_COOLDOWN_SECONDS
            }
        progress.running.add(room_id)
        task = asyncio.create_task(_resync_in_background(app, room_id, clock))
        tasks = getattr(app.state, "background_tasks", None)
        if tasks is not None:
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return True
    except Exception:
        logger.warning("Could not start an invite level check", exc_info=True)
        return False
