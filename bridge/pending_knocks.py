"""Letting in knocks that came before a grant.

A knock on a Remote User Room from someone the bridge can't yet vouch for
is left alone (``bridge.membership.maybe_handle_knock``), and a knock never
fires again on its own. So right after an mxid or homeserver grant, every
Remote User Room is checked for a knock the grant now allows, as in
matrix-appservice-activitypub. This reads each room's state and can take a
while, so it runs after the grant has been answered.
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import FastAPI, Request

from bridge.inviting import invite_into_bridge_room
from bridge.synapse_client import SynapseError
from bridge.third_party import may_enter_rooms

logger = logging.getLogger(__name__)

# How many rooms are read at once.
_CONCURRENCY = 8
# Running scans, kept so they aren't garbage-collected mid-run.
_RUNNING: set[asyncio.Task] = set()


async def accept_pending_knocks(app: FastAPI, *, mxid: str = "", homeserver: str = "") -> int:
    """Let in every waiting knock by ``mxid``, or by anyone on
    ``homeserver``, on a Remote User Room, if they may now enter. Returns
    how many were let in."""
    homeserver = homeserver.lower()
    synapse = app.state.synapse
    accepted = 0
    gate = asyncio.Semaphore(_CONCURRENCY)

    async def knockers(room_id: str, reader: str) -> list[str]:
        if mxid:
            content = await synapse.get_room_state(room_id, "m.room.member", mxid, as_user_id=reader)
            return [mxid] if (content or {}).get("membership") == "knock" else []
        return [
            event.get("state_key", "")
            for event in await synapse.get_full_state(room_id, as_user_id=reader)
            if event.get("type") == "m.room.member"
            and (event.get("content") or {}).get("membership") == "knock"
            and str(event.get("state_key", "")).partition(":")[2].lower() == homeserver
        ]

    async def check(room_id: str, ghost: str) -> None:
        nonlocal accepted
        async with gate:
            try:
                waiting = await knockers(room_id, ghost)
            except SynapseError:
                return
            for knocker in waiting:
                if not await may_enter_rooms(app, knocker):
                    continue
                try:
                    await invite_into_bridge_room(app, room_id, knocker, ghost)
                    accepted += 1
                except SynapseError:
                    logger.warning("Could not let %s into %s", knocker, room_id, exc_info=True)

    remotes = await app.state.repository.list_remote_accounts()
    await asyncio.gather(*(check(r.room_id, r.ghost_user_id) for r in remotes if r.room_id))
    return accepted


def accept_pending_knocks_later(
    request: Request, room_id: str, done_message: str, *, mxid: str = "", homeserver: str = ""
) -> None:
    """``accept_pending_knocks`` once the grant has been answered, then
    ``done_message`` (with ``{n}``) if any knock was let in. From the
    widget it goes to the admin's notifications room."""
    from bridge.commands import notice  # bridge.commands imports what imports this module

    async def run() -> None:
        try:
            accepted = await accept_pending_knocks(request.app, mxid=mxid, homeserver=homeserver)
        except Exception:
            logger.exception("Letting in knocks from before the grant for %s failed", mxid or homeserver)
            return
        if accepted:
            await notice(request, room_id, done_message.format(n=accepted))

    task = asyncio.create_task(run())
    tasks = getattr(request.app.state, "background_tasks", None)
    for tracked in (_RUNNING, *([tasks] if tasks is not None else [])):
        tracked.add(task)
        task.add_done_callback(tracked.discard)
