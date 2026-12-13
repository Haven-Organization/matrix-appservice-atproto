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
- **Only what's worth storing.** Nothing is sent while a post has no
  counts at all, nor when they haven't changed since the last event.
- **Where from.** ``app.bsky.feed.getPosts`` on the public AppView.

``bridge.post_counts`` off turns all of it off. No database state: the
cooldown is kept in memory, and after a restart read back from the newest
event's ``fetched_at``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import FastAPI

from bridge.atproto.identity import _PUBLIC_APPVIEW, fetch_public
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


def _bot(config: Any) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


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
    return {k: content[k] for k in _NUMBER_FIELDS if k in content}


def _worth_storing(counts: dict[str, Any]) -> bool:
    return any(counts.get(k) for k in _NUMBER_FIELDS)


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
    bot = _bot(config)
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
    if counts is None or _comparable(counts) == _comparable(previous):
        return
    if previous is None and not _worth_storing(counts):
        return
    content = {
        **counts,
        "source": _PUBLIC_APPVIEW,
        "fetched_at": int(time.time() * 1000),
        "m.relates_to": {"rel_type": "m.reference", "event_id": event_id},
    }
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
