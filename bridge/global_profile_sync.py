"""Keeping a Profile Room's name, avatar and banner following its owner's
global Matrix profile, as in matrix-appservice-activitypub and
matrix-appservice-nostr.

Turned on per Profile Room (the widget's Create Profile "Sync name, avatar
and banner", or ``]sync profile on``) and kept in ``bridge_state`` under
``profile_sync:<room ID>`` as JSON: ``on``, whose room it is (``user``),
and the global ``display_name``, ``avatar_mxc`` and ``banner_mxc`` last
applied. ``pending`` holds values chosen at creation that the bot lacked
the power to set, for ``profile_sync_now`` to retry.

The global banner is the MSC4133 profile field ``chat.commet.profile_banner``
(a bare ``mxc://`` string); the room's is MSC4221 state, as ``]banner``
sets it. The global profile is read from the homeserver's ordinary profile
endpoint, never an admin API.

What sets it off:

- the owner's ``m.room.member`` in their Profile Room changing name or
  avatar. That may only be a per-room nickname, so it is checked against
  the global profile and only a change there is applied;
- a poll every ``bridge.profile_sync_interval_minutes``, which also catches
  banner changes (they never reach rooms as member events).

Several bridges may follow the same shared Profile Room. So none of them
fight, each waits its own fixed offset before acting (ActivityPub 0 s, this
bridge ``SYNC_DELAY_SECONDS``, Nostr 30 s), the poll fires at that offset
past each interval of the wall clock, and right before each send the
room's current state is read again: a field that already matches is never
sent. Each bridge then records the global values as applied, whoever sent
them. The room's own state change is what publishes the profile to
Bluesky (``bridge.profile_posts.maybe_handle_profile_room_state``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI

from bridge.domain_bots import acting_bot
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

# This bridge's place among the bridges that may share a Profile Room
# (ActivityPub 0 s, ATProto 15 s, Nostr 30 s).
SYNC_DELAY_SECONDS = 15.0

GLOBAL_BANNER_FIELD = "chat.commet.profile_banner"
KEY_PREFIX = "profile_sync:"

# The synced fields: field -> (room state type, content key).
SYNCED_FIELDS: dict[str, tuple[str, str]] = {
    "display_name": ("m.room.name", "name"),
    "avatar_mxc": ("m.room.avatar", "url"),
    "banner_mxc": (PROFILE_BANNER_STATE_TYPE, "url"),
}
# Everything a Profile Room's profile is made of: the synced fields and the bio.
ROOM_FIELDS: dict[str, tuple[str, str]] = {**SYNCED_FIELDS, "bio": ("m.room.topic", "topic")}
_IMAGE_FIELDS = frozenset({"avatar_mxc", "banner_mxc"})


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _mxc(value: Any) -> str | None:
    return value if isinstance(value, str) and value.startswith("mxc://") else None


async def global_profile(app: FastAPI, user_id: str) -> dict[str, str | None]:
    """The user's global Matrix display name, avatar and banner, from the
    homeserver's profile endpoint. Raises ``SynapseError``."""
    profile = await app.state.synapse.get_profile(user_id) or {}
    name = profile.get("displayname")
    return {
        "display_name": name if isinstance(name, str) and name.strip() else None,
        "avatar_mxc": _mxc(profile.get("avatar_url")),
        "banner_mxc": _mxc(profile.get(GLOBAL_BANNER_FIELD)),
    }


# stored state


def _key(room_id: str) -> str:
    return KEY_PREFIX + room_id


async def load_state(app: FastAPI, room_id: str) -> dict[str, Any] | None:
    raw = await app.state.repository.get_value(_key(room_id))
    try:
        state = json.loads(raw) if raw else None
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


async def save_state(app: FastAPI, room_id: str, state: dict[str, Any]) -> None:
    await app.state.repository.set_value(_key(room_id), json.dumps(state, sort_keys=True))


async def sync_enabled(app: FastAPI, room_id: str) -> bool:
    return bool((await load_state(app, room_id) or {}).get("on"))


def _locks(app: FastAPI) -> dict[str, asyncio.Lock]:
    locks = getattr(app.state, "profile_sync_locks", None)
    if locks is None:
        locks = app.state.profile_sync_locks = {}
    return locks


# applying values to a room


@dataclass
class Applied:
    """What ``apply_to_room`` did: the fields the room now has (sent, or
    already so), the state types the bot lacked the power to set, and the
    fields that failed otherwise."""

    done: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    needs_power: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    # Fields the room's owner may not set themselves, so never set for them.
    not_permitted: list[str] = field(default_factory=list)


def _same(field_name: str, current: dict[str, Any] | None, wanted: str | None) -> bool:
    _state_type, key = ROOM_FIELDS[field_name]
    have = (current or {}).get(key)
    have = have if isinstance(have, str) else ""
    return have == (wanted or "")


def _content(field_name: str, wanted: str | None) -> dict[str, Any]:
    _state_type, key = ROOM_FIELDS[field_name]
    if field_name in _IMAGE_FIELDS and not wanted:
        return {}  # a removed image: no url, as "]banner remove" does
    return {key: wanted or ""}


_PRE_V12_ROOM_VERSIONS = frozenset(str(version) for version in range(1, 12))
# Above any power level a room can give: a room v12 creator's.
CREATOR_LEVEL = 2**53


def _by_type(state: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        event.get("type"): event
        for event in state
        if isinstance(event, dict) and event.get("state_key") == ""
    }


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def power_level(state: list[dict[str, Any]], user_id: str) -> int:
    """``user_id``'s power level by the room's current state events."""
    by_type = _by_type(state)
    create = by_type.get("m.room.create") or {}
    create_content = create.get("content") or {}
    if str(create_content.get("room_version", "1")) not in _PRE_V12_ROOM_VERSIONS:
        if user_id in {create.get("sender"), *(create_content.get("additional_creators") or [])}:
            return CREATOR_LEVEL
    levels_event = by_type.get("m.room.power_levels")
    if levels_event is None:
        return 100 if create.get("sender") == user_id else 0
    levels = levels_event.get("content") or {}
    return _int((levels.get("users") or {}).get(user_id, levels.get("users_default", 0)), 0)


def required_level(state: list[dict[str, Any]], state_type: str) -> int:
    """The power level sending ``state_type`` (state key "") needs."""
    levels_event = _by_type(state).get("m.room.power_levels")
    if levels_event is None:
        return 0  # no power levels yet: state needs 0
    levels = levels_event.get("content") or {}
    return _int((levels.get("events") or {}).get(state_type, levels.get("state_default", 50)), 50)


def may_set(state: list[dict[str, Any]], user_id: str, state_type: str) -> bool:
    """Whether ``user_id`` has the power to send ``state_type`` (state key
    "") by the room's current state events. A room v12 creator always may."""
    return power_level(state, user_id) >= required_level(state, state_type)


# The state types a Profile Room's profile is set with.
PROFILE_STATE_TYPES = tuple(state_type for state_type, _key in ROOM_FIELDS.values())


def profile_level(state: list[dict[str, Any]]) -> int:
    """The level needed to set all of a Profile Room's profile."""
    return max(required_level(state, state_type) for state_type in PROFILE_STATE_TYPES)


async def apply_to_room(app: FastAPI, room_id: str, wanted: dict[str, str | None], *, owner: str) -> Applied:
    """Set the room's name, avatar, banner and topic (``ROOM_FIELDS``) to
    ``wanted`` as the bot, field by field. The room's state is read right
    before: a field that already matches is not sent, and one ``owner``
    (whose profile it is) couldn't set themselves is skipped, since the bot
    never does for them what they may not. Never raises for a homeserver
    error."""
    synapse = app.state.synapse
    bot = _bot(app)
    result = Applied()
    try:
        state = await synapse.get_full_state(room_id, as_user_id=bot)
    except SynapseError:
        logger.warning("Could not read the state of %s", room_id, exc_info=True)
        result.failed.extend(name for name, value in wanted.items() if not (name == "display_name" and not value))
        return result
    current_by_type = {
        event.get("type"): event.get("content") or {}
        for event in state
        if isinstance(event, dict) and event.get("state_key") == ""
    }
    for field_name, value in wanted.items():
        state_type, _key_name = ROOM_FIELDS[field_name]
        if field_name == "display_name" and not value:
            continue  # a room keeps its name rather than losing it
        if _same(field_name, current_by_type.get(state_type), value):
            result.done.append(field_name)
            continue
        if not may_set(state, owner, state_type):
            logger.info("Not setting %s in %s: %s may not set it themselves", state_type, room_id, owner)
            result.not_permitted.append(field_name)
            continue
        try:
            await synapse.send_state_event(room_id, state_type, _content(field_name, value), as_user_id=bot)
        except SynapseError as exc:
            if exc.status_code == 403:
                logger.info("No power to set %s in %s", state_type, room_id)
                result.needs_power.append(state_type)
            else:
                logger.warning("Could not set %s in %s", state_type, room_id, exc_info=True)
                result.failed.append(field_name)
            continue
        result.done.append(field_name)
        result.sent.append(field_name)
    return result


# syncing


async def _owner(app: FastAPI, room_id: str, state: dict[str, Any]) -> str | None:
    """Whose global profile the room follows: its identity's owner, if the
    room is still a Profile Room of the user sync was turned on for."""
    account = await app.state.repository.get_account_for_profile_room(room_id)
    if account is None or account.matrix_user_id != state.get("user"):
        return None
    return account.matrix_user_id


def _changed(profile: dict[str, str | None], state: dict[str, Any], *, force: bool) -> dict[str, str | None]:
    """The global values to apply: those that differ from the last applied
    (all of them with ``force``). A global profile without a display name
    leaves the room's name alone."""
    return {
        name: profile[name]
        for name in SYNCED_FIELDS
        if not (name == "display_name" and profile[name] is None)
        and (force or profile[name] != state.get(name))
    }


async def sync_room(app: FastAPI, room_id: str, *, delay: bool, force: bool = False) -> Applied | None:
    """Bring a sync-on Profile Room up to date with its owner's global
    profile. ``delay`` waits this bridge's offset first (``SYNC_DELAY_SECONDS``)
    and then looks again; ``force`` compares every field with the room's
    state instead of only those changed since last applied. ``None`` if
    there was nothing to do."""
    async with _locks(app).setdefault(room_id, asyncio.Lock()):
        state = await load_state(app, room_id)
        if not state or not state.get("on"):
            return None
        owner = await _owner(app, room_id, state)
        if owner is None:
            return None
        try:
            changed = _changed(await global_profile(app, owner), state, force=force)
        except SynapseError:
            logger.warning("Could not read the global profile of %s", owner, exc_info=True)
            return None
        if not changed:
            return None
        if delay and SYNC_DELAY_SECONDS > 0:
            await asyncio.sleep(SYNC_DELAY_SECONDS)
            state = await load_state(app, room_id)
            if not state or not state.get("on") or await _owner(app, room_id, state) != owner:
                return None
            try:
                changed = _changed(await global_profile(app, owner), state, force=force)
            except SynapseError:
                logger.warning("Could not read the global profile of %s", owner, exc_info=True)
                return None
            if not changed:
                return None
        applied = await apply_to_room(app, room_id, changed, owner=owner)
        for name in applied.done:
            state[name] = changed[name]
        await save_state(app, room_id, state)
        if applied.sent:
            logger.info("Synced %s of %s from their global profile", ", ".join(applied.sent), room_id)
        return applied


async def turn_on(app: FastAPI, room_id: str, user_id: str) -> Applied:
    """Turn sync on for a Profile Room and apply the global profile now,
    against the room's current state."""
    state = await load_state(app, room_id) or {}
    state.update(on=True, user=user_id)
    await save_state(app, room_id, state)
    return await sync_room(app, room_id, delay=False, force=True) or Applied()


async def turn_off(app: FastAPI, room_id: str) -> None:
    state = await load_state(app, room_id) or {}
    state["on"] = False
    await save_state(app, room_id, state)


async def sync_now(app: FastAPI, room_id: str) -> Applied:
    """Re-apply what is stored for the room: the values the bot couldn't
    set before (``pending``), and with sync on the global profile."""
    result = Applied()
    state = await load_state(app, room_id) or {}
    pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
    if pending:
        wanted = {name: value for name, value in pending.items() if name in ROOM_FIELDS}
        owner = await _owner(app, room_id, state)
        if owner is None:
            return result
        result = await apply_to_room(app, room_id, wanted, owner=owner)
        state = await load_state(app, room_id) or {}
        left = {name: value for name, value in wanted.items() if name not in result.done}
        if left:
            state["pending"] = left
        else:
            state.pop("pending", None)
        await save_state(app, room_id, state)
    if state.get("on"):
        synced = await sync_room(app, room_id, delay=False, force=True) or Applied()
        result.done += synced.done
        result.sent += synced.sent
        result.needs_power = list(dict.fromkeys(result.needs_power + synced.needs_power))
        result.failed += synced.failed
        result.not_permitted += synced.not_permitted
    return result


# what sets it off


def _profile_changed(event: dict[str, Any]) -> bool:
    content = event.get("content") or {}
    previous = (event.get("unsigned") or {}).get("prev_content") or {}
    if content.get("membership") != "join" or previous.get("membership") != "join":
        return False
    return content.get("displayname") != previous.get("displayname") or content.get("avatar_url") != previous.get(
        "avatar_url"
    )


async def maybe_handle_owner_profile_change(app: FastAPI, event: dict[str, Any]) -> bool:
    """A Profile Room owner's name or avatar changed in their sync-on
    Profile Room: check their global profile (in the background, after
    this bridge's offset). True if it was such an event."""
    if event.get("type") != "m.room.member" or not _profile_changed(event):
        return False
    room_id = event.get("room_id", "")
    user = event.get("state_key", "")
    state = await load_state(app, room_id) if room_id else None
    if not state or not state.get("on") or state.get("user") != user:
        return False
    # Imported here: bridge.follows imports much of the bridge.
    from bridge.follows import run_in_background

    run_in_background(app, _logged_sync(app, room_id))
    return True


async def _logged_sync(app: FastAPI, room_id: str) -> None:
    try:
        await sync_room(app, room_id, delay=True)
    except Exception:
        logger.exception("Profile sync of %s failed", room_id)


def poll_slot(now: float, period: float, offset: float = SYNC_DELAY_SECONDS) -> int:
    """Which poll interval ``now`` (seconds since the epoch) is in, with
    intervals starting ``offset`` seconds past each multiple of ``period``:
    bridges with the same interval poll in turn, at their own offsets."""
    return math.floor((now - offset) / period)


async def poll_once(app: FastAPI) -> None:
    """One pass over every sync-on Profile Room. Errors are logged."""
    for key, raw in (await app.state.repository.list_values(KEY_PREFIX)).items():
        try:
            if not json.loads(raw).get("on"):
                continue
        except (ValueError, AttributeError):
            continue
        room_id = key[len(KEY_PREFIX):]
        try:
            # The poll itself fires at this bridge's offset.
            await sync_room(app, room_id, delay=False)
        except Exception:
            logger.exception("Profile sync of %s failed", room_id)


async def profile_sync_loop(app: FastAPI, *, clock=time.time) -> None:
    """Poll every ``bridge.profile_sync_interval_minutes`` (read afresh
    each time; 0 is off), at this bridge's offset past each interval."""
    last_slot: int | None = None
    while True:
        minutes = app.state.config.bridge.profile_sync_interval_minutes
        if minutes <= 0:
            last_slot = None
            await asyncio.sleep(60)
            continue
        period = minutes * 60.0
        now = clock()
        slot = poll_slot(now, period)
        if last_slot is not None and slot != last_slot:
            try:
                await poll_once(app)
            except Exception:
                logger.exception("Profile sync poll failed")
        last_slot = slot
        next_at = (slot + 1) * period + SYNC_DELAY_SECONDS
        await asyncio.sleep(min(max(next_at - clock(), 0.5), 60.0))


# sibling bridges in a shared Profile Room
#
# Trusted only by config: appservice.other_bot_users, the exact MXIDs of the
# other bridges' bots. Never by pattern (other_bridge_users also matches
# their ghosts) or by anything in the room.

SIBLING_GRANT_WAIT_SECONDS = 30.0
SIBLING_GRANT_POLL_SECONDS = 2.0
# Of the bridges sharing a Profile Room, only the leader (see _grant_leader)
# raises a joining sibling bot at once. Any other waits this long, then
# raises it only if it still lacks the power. Well inside the joining
# bridge's own SIBLING_GRANT_WAIT_SECONDS.
SIBLING_GRANT_FALLBACK_SECONDS = 10.0
# One delayed fallback per (room, joining bot).
_fallbacks: dict[tuple[str, str], asyncio.Task] = {}


def sibling_bots(config: Any) -> list[str]:
    return list(config.appservice.other_bot_users)


def sibling_bots_beside(config: Any, bot: str) -> list[str]:
    """The sibling bots to invite into a Profile Room ``bot`` runs: of each
    other bridge (its bots share a localpart, one per server name), the
    one on ``bot``'s server name when it is listed, else all of its
    listed ones."""
    server = bot.partition(":")[2]
    by_bridge: dict[str, list[str]] = {}
    for sibling in sibling_bots(config):
        by_bridge.setdefault(sibling.partition(":")[0], []).append(sibling)
    chosen: list[str] = []
    for siblings in by_bridge.values():
        same = [sibling for sibling in siblings if sibling.partition(":")[2] == server]
        chosen.extend(same or siblings)
    return chosen


async def _inviter(app: FastAPI, event: dict[str, Any]) -> str | None:
    """Who sent the invite a join follows, if it followed one."""
    unsigned = event.get("unsigned") or {}
    if (unsigned.get("prev_content") or {}).get("membership") != "invite":
        return None
    if isinstance(unsigned.get("prev_sender"), str):
        return unsigned["prev_sender"]
    replaced = unsigned.get("replaces_state")
    if not isinstance(replaced, str):
        return None
    try:
        previous = await app.state.synapse.get_event(event.get("room_id", ""), replaced, as_user_id=_bot(app))
    except SynapseError:
        return None
    return (previous or {}).get("sender")


def _grant_target(state: list[dict[str, Any]], granter: str, joiner: str, owner: str) -> int | None:
    """The level ``granter`` would raise ``joiner`` to: what setting the
    profile needs, but never above ``granter``'s or ``owner``'s own level.
    None when ``joiner`` has enough already or ``granter`` can't raise it."""
    if _by_type(state).get("m.room.power_levels") is None:
        return None  # no power levels: anyone may set the profile
    needed = profile_level(state)
    current = power_level(state, joiner)
    if current >= needed:
        return None
    own = power_level(state, granter)
    if own < required_level(state, "m.room.power_levels") or own <= current:
        return None
    target = min(needed, own, power_level(state, owner))
    return target if target > current else None


def _joined(state: list[dict[str, Any]]) -> set[str]:
    return {
        event.get("state_key")
        for event in state
        if isinstance(event, dict) and event.get("type") == "m.room.member"
        and (event.get("content") or {}).get("membership") == "join"
    }


def _grant_leader(state: list[dict[str, Any]], bots: list[str], joiner: str, owner: str) -> str | None:
    """Which of ``bots`` (this bridge's bot and the sibling bots in the room)
    raises ``joiner``: of those able to, room v12+ creators first, then the
    highest power level, then the lowest MXID. Every bridge works this out
    the same way, so only one sends."""
    able = [bot for bot in dict.fromkeys(bots) if bot != joiner and _grant_target(state, bot, joiner, owner) is not None]
    able.sort(key=lambda bot: (power_level(state, bot) != CREATOR_LEVEL, -power_level(state, bot), bot))
    return able[0] if able else None


async def _send_grant(app: FastAPI, room_id: str, joiner: str, owner: str, *, require_joined: bool = False) -> bool:
    """Raise ``joiner`` by the room's state as it is right now. True when a
    power levels event was sent."""
    synapse = app.state.synapse
    bot = acting_bot(app, room_id)
    try:
        state = await synapse.get_full_state(room_id, as_user_id=bot)
    except SynapseError:
        logger.warning("Could not read the state of %s", room_id, exc_info=True)
        return False
    if require_joined and joiner not in _joined(state):
        return False
    target = _grant_target(state, bot, joiner, owner)
    if target is None:
        return False
    levels = json.loads(json.dumps(_by_type(state)["m.room.power_levels"].get("content") or {}))
    levels.setdefault("users", {})[joiner] = target
    try:
        await synapse.send_state_event(room_id, "m.room.power_levels", levels, as_user_id=bot)
    except SynapseError:
        logger.warning("Could not raise %s's power level in %s", joiner, room_id, exc_info=True)
        return False
    logger.info("Raised %s's power level in Profile Room %s to %d", joiner, room_id, target)
    return True


async def _grant_fallback(app: FastAPI, room_id: str, joiner: str, owner: str) -> None:
    """When the leader didn't raise ``joiner`` in time, do it."""
    await asyncio.sleep(SIBLING_GRANT_FALLBACK_SECONDS)
    await _send_grant(app, room_id, joiner, owner, require_joined=True)


def _schedule_fallback(app: FastAPI, room_id: str, joiner: str, owner: str) -> None:
    key = (room_id, joiner)
    running = _fallbacks.get(key)
    if running is not None and not running.done():
        return
    task = asyncio.create_task(_grant_fallback(app, room_id, joiner, owner))
    _fallbacks[key] = task
    tasks = getattr(app.state, "background_tasks", None)
    if tasks is not None:
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def done(finished: asyncio.Task) -> None:
        if _fallbacks.get(key) is finished:
            del _fallbacks[key]
        if not finished.cancelled() and finished.exception() is not None:
            logger.warning("Sibling grant fallback failed in %s", room_id, exc_info=finished.exception())

    task.add_done_callback(done)


async def maybe_grant_sibling_power(app: FastAPI, event: dict[str, Any]) -> bool:
    """A sibling bridge's bot joined one of this bridge's Profile Rooms on
    its owner's invite: raise its power level to what setting the profile
    needs, never above this bot's or the owner's own level, and never
    lowering it. When several bridges share the room only the leader
    (``_grant_leader``) does it at once; the others check again after
    ``SIBLING_GRANT_FALLBACK_SECONDS`` in the background. True if it was
    such a join."""
    if event.get("type") != "m.room.member" or (event.get("content") or {}).get("membership") != "join":
        return False
    sibling = event.get("state_key", "")
    room_id = event.get("room_id", "")
    if sibling not in sibling_bots(app.state.config) or not room_id:
        return False
    account = await app.state.repository.get_account_for_profile_room(room_id)
    if account is None:
        return False
    owner = account.matrix_user_id
    if await _inviter(app, event) != owner:
        return False
    # The bot that runs the room: a domain bot's power is its own.
    bot = acting_bot(app, room_id)
    try:
        state = await app.state.synapse.get_full_state(room_id, as_user_id=bot)
    except SynapseError:
        logger.warning("Could not read the state of %s", room_id, exc_info=True)
        return True
    if _grant_target(state, bot, sibling, owner) is None:
        return True
    joined = _joined(state)
    leader = _grant_leader(state, [bot, *(s for s in sibling_bots(app.state.config) if s in joined)], sibling, owner)
    if leader != bot:
        logger.info("Leaving raising %s's power level in %s to %s", sibling, room_id, leader)
        _schedule_fallback(app, room_id, sibling, owner)
        return True
    # Read again right before sending: another bridge may have just done it.
    await _send_grant(app, room_id, sibling, owner)
    return True


async def wait_for_sibling_grant(app: FastAPI, room_id: str, wanted: dict[str, str | None]) -> None:
    """When this bot can't set some of the ``wanted`` fields that differ from
    the room's, and a sibling bridge's bot in the room could raise its
    level, give that bridge a while to (see ``maybe_grant_sibling_power``)
    before going on without."""
    synapse = app.state.synapse
    bot = acting_bot(app, room_id)
    waited = 0.0
    while True:
        try:
            state = await synapse.get_full_state(room_id, as_user_id=bot)
        except SynapseError:
            return
        current = {event.get("type"): event.get("content") or {} for event in _by_type(state).values()}
        state_types = [
            ROOM_FIELDS[name][0]
            for name, value in wanted.items()
            if not (name == "display_name" and not value) and not _same(name, current.get(ROOM_FIELDS[name][0]), value)
        ]
        if not state_types:
            return
        needed = max(required_level(state, state_type) for state_type in state_types)
        if power_level(state, bot) >= needed:
            return
        if waited == 0.0:
            grant_level = required_level(state, "m.room.power_levels")
            members = {
                event.get("state_key")
                for event in state
                if isinstance(event, dict) and event.get("type") == "m.room.member"
                and (event.get("content") or {}).get("membership") == "join"
            }
            if not any(
                sibling in members and power_level(state, sibling) >= max(needed, grant_level)
                for sibling in sibling_bots(app.state.config)
            ):
                return
        if waited >= SIBLING_GRANT_WAIT_SECONDS:
            logger.info("No sibling bridge raised this bot's power level in %s", room_id)
            return
        await asyncio.sleep(SIBLING_GRANT_POLL_SECONDS)
        waited += SIBLING_GRANT_POLL_SECONDS
