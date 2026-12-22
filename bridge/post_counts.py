"""Like, repost, reply and quote counts of mirrored posts, as Bluesky
reports them.

A mirrored post's Matrix reactions only show what Matrix users did;
Bluesky knows everyone's. Those numbers are kept in a hidden
``COUNTS_EVENT_TYPE`` event the bot sends with an ``m.reference`` relation
to the mirrored post, the newest one being current. Clients don't show the
type; a reader asks for the post's newest one
(``/relations/{post}/m.reference/software.haven.post_counts?dir=b&limit=1``).
matrix-appservice-activitypub and -nostr keep the same event.

Content: ``likes``, ``reposts``, ``replies`` and ``quotes`` (each only when
Bluesky says), ``source`` (the AppView asked) and ``fetched_at`` (Unix
ms). Bluesky has no emoji reactions, so there is no ``reactions`` here.

- **When.** Once when a post is imported (``import``, a backfill, the
  conversation or quoted post a mirrored post needs, a reposted post), and
  again each time a local user likes, reposts, quotes or replies to it, or
  takes a like or repost back, at most once per
  ``bridge.post_counts_refresh_seconds`` per post. An interaction inside
  that wait is picked up by one refresh at its end. An interaction's
  refresh waits ``SETTLE_SECONDS`` first, for the count to include it. A brand new post
  arriving live isn't asked about: it has nothing to count yet.
- **Net of what Matrix shows.** The post's own Matrix reactions already
  show some of the same people: a local user's 👍 or 🔁 the bridge turned
  into a like or repost, and anything a ghost mirrored in. Each of those is
  taken off the matching number (👍 in any skin tone from ``likes``, 🔁
  from ``reposts``), floored at 0, and ``matrix_excluded`` lists the
  numbers this applies to, so a client shows Matrix's count plus this one.
  A Matrix reaction the bridge never sent isn't in Bluesky's count, so it
  isn't taken off. Reposts Matrix shows as MSC4501 repost records (a
  followed account's mirrored repost card, a local user's card for a
  repost made from Matrix) come off ``reposts`` too, each person once
  however many ways Matrix shows them. Replies aren't netted yet.
- **Only what's worth storing.** Nothing is sent while a post has no
  counts at all, nor when they haven't changed since the last event.
- **Where from.** ``app.bsky.feed.getPosts`` on the public AppView.

``bridge.post_counts`` off turns all of it off. No database state: the
cooldown is kept in memory, and after a restart read back from the newest
event's ``fetched_at``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any

from fastapi import FastAPI

from bridge.atproto.identity import _PUBLIC_APPVIEW, fetch_public
from bridge.domain_bots import acting_bot
from bridge.ghost_ids import ghost_user_id
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

COUNTS_EVENT_TYPE = "software.haven.post_counts"

# getPosts field -> content field
_FIELDS = {"likeCount": "likes", "repostCount": "reposts", "replyCount": "replies", "quoteCount": "quotes"}
_NUMBER_FIELDS = tuple(_FIELDS.values())

# Post URI -> time.monotonic() of the last refresh started.
_last_refresh: dict[str, float] = {}
# Posts with a refresh already waiting for their cooldown to end.
_waiting: set[str] = set()
_RUNNING: set[asyncio.Task] = set()
# How long an interaction's refresh waits first: the post's server (or
# Bluesky's AppView) takes a moment to count what was just sent to it.
SETTLE_SECONDS = 15.0
# The AppView is asked about a few posts at a time, so a backfill doesn't
# fire dozens of requests at once.
_FETCHING = asyncio.Semaphore(3)


def _in_background(coroutine: Any) -> None:
    task = asyncio.create_task(coroutine)
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)


def _enabled(config: Any) -> bool:
    return bool(getattr(config.bridge, "post_counts", True))


def _cooldown(config: Any) -> float:
    return float(getattr(config.bridge, "post_counts_refresh_seconds", 300))


def _number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


async def fetch_counts(app: FastAPI, uri: str) -> dict[str, Any] | None:
    """The post's counts as the AppView reports them, or None if it can't
    say (unreachable, or it doesn't know the post)."""
    response = await fetch_public(
        app.state.http_client, f"{_PUBLIC_APPVIEW}/xrpc/app.bsky.feed.getPosts", params={"uris": [uri]}
    )
    if response is None:
        return None
    try:
        posts = response.json().get("posts") or []
    except (ValueError, AttributeError):
        return None
    view = next((p for p in posts if isinstance(p, dict) and p.get("uri") == uri), None)
    if view is None:
        return None
    return {name: n for key, name in _FIELDS.items() if (n := _number(view.get(key))) is not None}


def _comparable(content: dict | None) -> dict[str, Any]:
    content = content or {}
    return {k: content[k] for k in (*_NUMBER_FIELDS, "matrix_excluded") if k in content}


# The numbers netted against the post's Matrix reactions.
MATRIX_EXCLUDED = ["likes", "reposts"]
_LIKE_COLLECTION = "app.bsky.feed.like"
_REPOST_COLLECTION = "app.bsky.feed.repost"
_VARIATION_SELECTOR_16 = "\ufe0f"
_SKIN_TONES = "\U0001F3FB\U0001F3FC\U0001F3FD\U0001F3FE\U0001F3FF"


def _bare_emoji(key: str) -> str:
    key = key.replace(_VARIATION_SELECTOR_16, "")
    for tone in _SKIN_TONES:
        key = key.replace(tone, "")
    return key


async def _has_record(app: FastAPI, matrix_user_id: str, collection: str, uri: str) -> bool:
    """Whether any of the user's accounts has a like/repost (``collection``)
    of ``uri``, however it was made: from this reaction, or earlier from
    a Bluesky app."""
    for account in await app.state.repository.list_accounts_for_user(matrix_user_id):
        for row in await app.state.repository.list_records(account.did):
            if row.collection == collection:
                try:
                    subject = (json.loads(row.source).get("record") or {}).get("subject") or {}
                except (ValueError, AttributeError):
                    continue
                if subject.get("uri") == uri:
                    return True
    return False


async def _record_reposters(app: FastAPI, uri: str, cid: str) -> set[str]:
    """Who Matrix shows reposting ``uri`` with an MSC4501 repost record
    (a repost card) rather than, or as well as, a 🔁: a followed account
    whose repost was mirrored (its ghost), and a local user whose repost
    was made from Matrix (the bridge leaves a card in their Profile Room).
    A local user's repost made in a Bluesky app has no card. Quotes are
    posts, not repost records, so none are here."""
    if not app.state.config.bridge.set_msc4501_relates_to:
        return set()  # the cards carry no relation: not repost records
    repository = app.state.repository
    people: set[str] = set()
    for card_uri in await repository.list_mirrored_repost_uris(cid):
        people.add(ghost_user_id(app, card_uri.removeprefix("at://").partition("/")[0]))
    for did, source in await repository.list_matrix_made_repost_sources():
        try:
            subject = (json.loads(source).get("record") or {}).get("subject") or {}
        except (ValueError, AttributeError):
            continue
        if subject.get("uri") == uri:
            account = await repository.get_account(did)
            if account is not None:
                people.add(account.matrix_user_id)
    return people


async def _already_counted(app: FastAPI, uri: str, room_id: str, event_id: str, bot: str, cid: str = "") -> list[str]:
    """The keys of the post's Matrix reactions Bluesky's counts already
    include: the ghosts' (mirrored from Bluesky), and a local user's whose
    account has a like (for 👍) or repost (for 🔁) of the post; plus a 🔁
    for each person Matrix shows reposting it with a repost record
    (``_record_reposters``). Each person once per kind, as Bluesky counts
    them."""
    config = app.state.config
    ghost_prefix = f"@{config.appservice.user_prefix}"
    try:
        events = await app.state.synapse.get_relations(room_id, event_id, "m.annotation", as_user_id=bot, limit=500)
    except SynapseError:
        events = []
    found = []
    seen: set[tuple[str, str]] = set()
    for event in events:
        if event.get("type") != "m.reaction":
            continue
        key = ((event.get("content") or {}).get("m.relates_to") or {}).get("key")
        bare = _bare_emoji(key) if isinstance(key, str) else ""
        if bare not in ("👍", "🔁"):
            continue
        sender = event.get("sender") or ""
        if (sender, bare) in seen:
            continue
        if not sender.startswith(ghost_prefix):
            collection = _LIKE_COLLECTION if bare == "👍" else _REPOST_COLLECTION
            if not await _has_record(app, sender, collection, uri):
                continue
        seen.add((sender, bare))
        found.append(key)
    # Reposts shown as repost records, once per person: someone with a 🔁
    # too is already counted.
    for person in await _record_reposters(app, uri, cid):
        if (person, "🔁") not in seen:
            seen.add((person, "🔁"))
            found.append("🔁")
    return found


def _net(counts: dict[str, Any], seen: list[str]) -> dict[str, Any]:
    """``counts`` less the reactions ``seen`` on the Matrix side."""
    counts = dict(counts)
    for key in seen:
        name = "likes" if _bare_emoji(key) == "👍" else "reposts"
        if name in counts:
            counts[name] = max(0, counts[name] - 1)
    return counts


def _worth_storing(counts: dict[str, Any]) -> bool:
    return any(counts.get(k) for k in _NUMBER_FIELDS)



# The room's list of whose counts events to count (Haven reads only those):
# room state, so only someone allowed to change it can add a sender, and
# where this bridge's bot can, it locks the event to power level 100.
SENDERS_EVENT_TYPE = "software.haven.post_counts.senders"
_SENDERS_LEVEL = 100
# Rooms whose list had the bot when last checked, and when. Another bridge
# writing the list at the same moment can drop it again, so it's checked
# anew after a while.
_LISTED: dict[str, float] = {}
_LISTED_TTL = 3600


async def ensure_listed(homeserver: Any, room_id: str, bot: str, ghost_prefix: str) -> bool:
    """Make sure ``room_id``'s senders list names ``bot``, leaving any
    other bridge's entry in it. True if it does. Where the bot can't change
    the room's state, its creator does if that's one of this bridge's
    ghosts (a ghost's own profile room)."""
    now = time.monotonic()
    if now - _LISTED.get(room_id, -_LISTED_TTL) < _LISTED_TTL:
        return True
    try:
        listed = await _list_bot(homeserver, room_id, bot, ghost_prefix)
    except SynapseError:
        logger.info("Could not list %s as a counts sender in %s", bot, room_id, exc_info=True)
        return False
    if len(_LISTED) > 50000:
        _LISTED.clear()
    _LISTED[room_id] = now
    return listed


async def _list_bot(homeserver: Any, room_id: str, bot: str, ghost_prefix: str) -> bool:
    state = await homeserver.get_full_state(room_id, as_user_id=bot)
    current = _state_content(state, SENDERS_EVENT_TYPE)
    levels = _state_content(state, "m.room.power_levels")
    events = levels.get("events") if isinstance(levels.get("events"), dict) else {}
    senders = [s for s in current.get("senders") or [] if isinstance(s, str) and s]
    locked = events.get(SENDERS_EVENT_TYPE) == _SENDERS_LEVEL
    if bot in senders and locked:
        return True
    power, creators = _power(state, levels)
    server = bot.partition(":")[2]
    actors = [bot, *(c for c in creators if c.startswith(ghost_prefix) and c.endswith(f":{server}"))]
    state_default = levels.get("state_default", 50)
    if not locked:
        needed = events.get("m.room.power_levels", state_default)
        actor = next((a for a in actors if power(a) >= max(_level(needed), _SENDERS_LEVEL)), None)
        if actor:
            content = {**levels, "events": {**events, SENDERS_EVENT_TYPE: _SENDERS_LEVEL}}
            await homeserver.send_state_event(room_id, "m.room.power_levels", content, as_user_id=actor)
            events = content["events"]
    if bot in senders:
        return True
    needed = _level(events.get(SENDERS_EVENT_TYPE, state_default))
    actor = next((a for a in actors if power(a) >= needed), None)
    if actor is None:
        return False
    await homeserver.send_state_event(
        room_id, SENDERS_EVENT_TYPE, {**current, "senders": [*senders, bot]}, as_user_id=actor
    )
    return True


# Room versions whose creators hold no special power; from version 12 on,
# the creators outrank everyone and aren't in the power levels' users.
_PLAIN_CREATOR_VERSIONS = frozenset(str(v) for v in range(1, 12))


def _state_content(state: list[dict], event_type: str) -> dict:
    for event in state:
        if event.get("type") == event_type and event.get("state_key") == "":
            content = event.get("content")
            return content if isinstance(content, dict) else {}
    return {}


def _level(value: Any) -> int | float:
    return value if isinstance(value, int) and not isinstance(value, bool) else math.inf


def _power(state: list[dict], levels: dict) -> tuple[Any, list[str]]:
    """A user's power level in the room, and the room's creators."""
    create = next((e for e in state if e.get("type") == "m.room.create" and e.get("state_key") == ""), {})
    content = create.get("content") if isinstance(create.get("content"), dict) else {}
    extra = content.get("additional_creators") if isinstance(content.get("additional_creators"), list) else []
    creators = [c for c in [create.get("sender"), *extra] if isinstance(c, str) and c]
    supreme = set() if str(content.get("room_version") or "1") in _PLAIN_CREATOR_VERSIONS else set(creators)
    users = levels.get("users") if isinstance(levels.get("users"), dict) else {}
    default = levels.get("users_default", 0)

    def power(user: str) -> int | float:
        if user in supreme:
            return math.inf
        value = users.get(user, default)
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return power, creators


async def _refresh(app: FastAPI, uri: str, *, interaction: bool) -> None:
    config = app.state.config
    synapse = app.state.synapse
    repository = app.state.repository
    if await repository.get_account(uri.removeprefix("at://").split("/", 1)[0]) is not None:
        return  # a local user's own post: its counts are this server's
    mirrored = await repository.get_mirrored_post(uri)
    if mirrored is None or not mirrored.event_ids:
        return
    room_id, event_id = mirrored.room_id, mirrored.event_ids[0]
    # The bot that runs the room: a domain bot's room lists and sends as it.
    bot = acting_bot(app, room_id)
    try:
        latest = await synapse.latest_relation(room_id, event_id, "m.reference", COUNTS_EVENT_TYPE, as_user_id=bot)
    except SynapseError:
        latest = None
    previous = (latest or {}).get("content") if (latest or {}).get("sender") == bot else None
    fetched_at = (previous or {}).get("fetched_at")
    if (
        not interaction
        and isinstance(fetched_at, (int, float))
        and time.time() * 1000 - fetched_at < _cooldown(config) * 1000
    ):
        return  # refreshed recently, before a restart
    async with _FETCHING:
        counts = await fetch_counts(app, uri)
    if counts is None:
        return
    counts = {**_net(counts, await _already_counted(app, uri, room_id, event_id, bot, mirrored.cid)), "matrix_excluded": MATRIX_EXCLUDED}
    if _comparable(counts) == _comparable(previous):
        return
    if previous is None and not _worth_storing(counts):
        return
    content = {
        **counts,
        "source": _PUBLIC_APPVIEW,
        "fetched_at": int(time.time() * 1000),
        "m.relates_to": {"rel_type": "m.reference", "event_id": event_id},
    }
    await ensure_listed(synapse, room_id, bot, f"@{config.appservice.user_prefix}")
    try:
        await synapse.send_message_event(room_id, content, as_user_id=bot, event_type=COUNTS_EVENT_TYPE)
    except SynapseError:
        logger.warning("Could not store the counts of %s", uri, exc_info=True)


async def _run(app: FastAPI, uri: str, *, interaction: bool, delay: float = 0) -> None:
    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await _refresh(app, uri, interaction=interaction)
    except Exception:
        logger.exception("Refreshing the counts of %s failed", uri)


async def _after_cooldown(app: FastAPI, uri: str, delay: float) -> None:
    await asyncio.sleep(delay)
    _waiting.discard(uri)
    _last_refresh[uri] = time.monotonic()
    await _run(app, uri, interaction=True)


def refresh_counts(app: FastAPI, uri: str | None, *, interaction: bool = True) -> None:
    """Fetch and store the counts of the mirrored post ``uri``, in the
    background. ``interaction``: a local user just acted on it, so it's
    refreshed even if the newest event is recent (the in-memory cooldown
    still applies); False on import. A post that isn't mirrored here (a
    local user's own, say) is left alone."""
    config = app.state.config
    if not uri or not uri.startswith("at://") or not _enabled(config):
        return
    now = time.monotonic()
    if len(_last_refresh) > 10000:
        for key in [k for k, at in _last_refresh.items() if now - at > _cooldown(config)]:
            del _last_refresh[key]
    wait = _cooldown(config) - (now - _last_refresh.get(uri, float("-inf")))
    if wait > 0:
        if interaction and uri not in _waiting:
            _waiting.add(uri)
            _in_background(_after_cooldown(app, uri, wait))
        return
    _last_refresh[uri] = now
    _in_background(_run(app, uri, interaction=interaction, delay=SETTLE_SECONDS if interaction else 0))
