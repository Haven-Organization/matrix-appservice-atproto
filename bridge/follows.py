"""Following and unfollowing remote accounts on a local user's behalf.

A follow is two things at once: an ``app.bsky.graph.follow`` record in the
local user's repository (what the rest of the network sees) and membership
of the remote account's Remote User Room (where its posts arrive). They
are kept together here, so that leaving the room unfollows and unfollowing
leaves the room.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from fastapi import FastAPI

from bridge.atproto.identity import RemoteIdentity
from bridge.inviting import invite_into_bridge_room
from bridge.pds import PdsError, Write
from bridge.remote_accounts import backfill, ensure_remote_account
from bridge.repository import Account, RemoteAccount
from bridge.spaces import add_room_to_space, remove_room_from_space
from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

FOLLOW_COLLECTION = "app.bsky.graph.follow"


def now_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def run_in_background(app: FastAPI, coroutine) -> None:
    """Run ``coroutine`` without making the caller wait, keeping a
    reference so it isn't garbage-collected mid-flight."""
    task = asyncio.create_task(coroutine)
    app.state.background_tasks.add(task)
    task.add_done_callback(app.state.background_tasks.discard)


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


async def invite_to_room(app: FastAPI, room_id: str, user_id: str, *, via_domain_bot: bool = True) -> None:
    """Invite ``user_id`` unless they're in already: from the bot, or for
    a user of an additional domain from that domain's bot (see
    ``bridge.inviting``) unless ``via_domain_bot`` is False."""
    synapse = app.state.synapse
    try:
        if user_id not in await synapse.get_joined_members(room_id, as_user_id=_bot(app)):
            if via_domain_bot:
                await invite_into_bridge_room(app, room_id, user_id, _bot(app))
            else:
                await synapse.invite_user(room_id, user_id, as_user_id=_bot(app))
    except SynapseError as exc:
        # M_FORBIDDEN here is typically "already invited".
        logger.info("Invite of %s to %s: %s", user_id, room_id, exc)


async def follow(
    app: FastAPI, account: Account, identity: RemoteIdentity, *, backfill_in_background: bool = True
) -> tuple[RemoteAccount, bool]:
    """Follow ``identity`` as ``account``. Returns the remote account and
    whether this was a new follow (False: already following). Raises
    ``SynapseError``/``PdsError`` if the room or record can't be made.

    A newly made room is filled with the account's recent posts, in the
    background unless ``backfill_in_background`` is False (a follows import,
    which follows one account after another, waits for each instead of
    starting hundreds at once)."""
    repository = app.state.repository
    remote, created = await ensure_remote_account(app, identity)
    already = await repository.get_follow_rkey(account.did, remote.did) is not None
    if not already:
        pds = app.state.pds
        rkey = pds.next_record_key()
        record = {"$type": FOLLOW_COLLECTION, "subject": remote.did, "createdAt": now_timestamp()}
        await pds.apply_writes(account.did, [Write("create", FOLLOW_COLLECTION, rkey, record)])
        await repository.add_follow(account.did, remote.did, rkey)
        app.state.jetstream.refresh()
    await invite_to_room(app, remote.room_id, account.matrix_user_id)
    await add_room_to_space(app, account.matrix_user_id, remote.room_id)
    if created:
        filling = backfill(app, remote, app.state.config.atproto.follow_backfill_count)
        if backfill_in_background:
            run_in_background(app, filling)
        else:
            try:
                await filling
            except Exception:
                logger.warning("Backfill of %s failed", remote.did, exc_info=True)
    return remote, not already


async def unfollow(app: FastAPI, account: Account, remote_did: str) -> bool:
    """Stop following. Returns False if ``account`` wasn't following."""
    repository = app.state.repository
    rkey = await repository.get_follow_rkey(account.did, remote_did)
    if rkey is None:
        return False
    try:
        await app.state.pds.apply_writes(account.did, [Write("delete", FOLLOW_COLLECTION, rkey)])
    except PdsError as exc:
        logger.info("Follow record %s of %s already gone: %s", rkey, account.did, exc.message)
    await repository.remove_follow(account.did, remote_did)
    app.state.jetstream.refresh()
    return True


async def unfollow_departed(app: FastAPI) -> None:
    """At startup: unfollow, for each local user, every account whose room
    they are no longer in. Leaving the room unfollows as it happens (see
    ``bridge.membership.maybe_handle_leave``); this catches a leave the
    bridge never saw, so nobody can stay following -- and have posts
    collected -- without being in the room they arrive in. A pending
    invite still counts as in."""
    repository = app.state.repository
    synapse = app.state.synapse
    for account in await repository.list_accounts():
        for remote in await repository.list_follows(account.did):
            try:
                member = await synapse.get_room_state(
                    remote.room_id, "m.room.member", account.matrix_user_id, as_user_id=_bot(app)
                )
            except SynapseError:
                continue  # can't tell: leave it be
            if (member or {}).get("membership") not in ("leave", "ban"):
                continue
            await remove_room_from_space(app, account.matrix_user_id, remote.room_id)
            if await unfollow(app, account, remote.did):
                logger.info("%s is no longer in %s: unfollowed %s", account.matrix_user_id, remote.room_id, remote.handle)
