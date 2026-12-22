"""``]posters``: who besides its owner may post as a Profile Room's
identity, from that room.

An allowed poster's messages in the room are handled exactly as the
owner's: posts, replies, quotes, reposts, likes and media all go out as
the room's identity, never as any identity of the poster's own. Anyone
may be one, on any homeserver; only the owner or a bridge admin may
change the list. A poster may edit, republish or delete only what was
made from their own messages. Outside the room nothing changes. If the
owner's own access is taken away (``bridge.third_party``), the posters
are parked with them. A banned user, or one whose access is
``matrix-only``, is no poster whatever the list says: an owner's
permission doesn't override a bridge admin's rule.

The list is kept per identity in ``bridge_state`` under
``profile_posters:<did>``, a JSON list of MXIDs, so deleting the
identity drops it with everything else kept about it.
"""

from __future__ import annotations

import json
import logging

from fastapi import FastAPI, Request

from bridge.admins import is_admin
from bridge.commands import bot_mxid, is_bot_user, notice
from bridge.follows import invite_to_room
from bridge.grants import _MXID_RE
from bridge.identities import acting_account
from bridge.repository import Account
from bridge.synapse_client import SynapseError
from bridge.third_party import MATRIX_ONLY, homeserver_of, is_local_user, may_use_bridge

logger = logging.getLogger(__name__)

POSTERS_KEY = "profile_posters:{did}"


async def list_posters(repository, did: str) -> list[str]:
    """The allowed posters of identity ``did``, in the order added."""
    raw = await repository.get_value(POSTERS_KEY.format(did=did))
    try:
        posters = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [mxid for mxid in posters if isinstance(mxid, str)] if isinstance(posters, list) else []


async def _save(repository, did: str, posters: list[str]) -> None:
    key = POSTERS_KEY.format(did=did)
    if posters:
        await repository.set_value(key, json.dumps(posters))
    else:
        await repository.delete_value(key)


async def _shut_out(repository, config, mxid: str) -> bool:
    """Whether a bridge admin banned ``mxid`` (an mxid rule at tier
    "banned"), or made a third party's access ``matrix-only`` (their own
    rule, or with none their homeserver's): an owner's permission doesn't
    override that. A local user is never matrix-only, whatever the rows
    say. Whether third-party access is on is not looked at."""
    rules = {(r.rule_type, r.value): r.tier for r in await repository.list_third_party_allows()}
    own = rules.get(("mxid", mxid))
    if own == "banned":
        return True
    if is_local_user(config, mxid):
        return False
    if own is not None:
        return own == MATRIX_ONLY
    return rules.get(("homeserver", homeserver_of(mxid))) == MATRIX_ONLY


async def is_poster(repository, account: Account, mxid: str, *, config) -> bool:
    """Whether ``mxid`` is one of ``account``'s allowed posters (its owner
    is not one). ``config`` is the bridge's, to tell local users apart."""
    return (mxid != account.matrix_user_id and mxid in await list_posters(repository, account.did)
            and not await _shut_out(repository, config, mxid))


async def poster_room_account(app: FastAPI, sender: str, room_id: str) -> Account | None:
    """The identity of the Profile Room ``room_id`` if ``sender`` is one of
    its allowed posters, else ``None`` (also for its owner)."""
    if not room_id or not sender:
        return None
    account = await app.state.repository.get_account_for_profile_room(room_id)
    if account is not None and await is_poster(app.state.repository, account, sender, config=app.state.config):
        return account
    return None


async def posting_account(
    app: FastAPI, sender: str, room_id: str, *, as_poster: bool = True
) -> tuple[Account | None, bool]:
    """Who acts for ``sender``'s reply, like or repost in ``room_id``, and
    whether it may go out. A reply in a Profile Room that lets them post
    (``as_poster``): its identity, while its owner may use the bridge. A
    like or repost (not ``as_poster``) is always their own. Anywhere
    else, as ``bridge.identities.acting_account``, while they may
    themselves."""
    account = await poster_room_account(app, sender, room_id) if as_poster else None
    if account is not None:
        return account, await may_use_bridge(app, account.matrix_user_id)
    if not await may_use_bridge(app, sender):
        return None, False
    return await acting_account(app, sender, room_id), True


async def poster_may_change(app: FastAPI, account: Account, sender: str, event_id: str) -> bool:
    """Whether ``sender`` may edit, republish or delete what ``account``
    published from ``event_id``: its owner anything, an allowed poster only
    what came from their own messages in the Profile Room."""
    if sender == account.matrix_user_id:
        return True
    if not account.profile_room_id or not await is_poster(app.state.repository, account, sender, config=app.state.config):
        return False
    try:
        event = await app.state.synapse.get_event(
            account.profile_room_id, event_id, as_user_id=bot_mxid(app.state.config)
        )
    except SynapseError:
        return False
    return bool(event) and event.get("sender") == sender


def _usage(p: str) -> str:
    return f"Usage: {p}posters | {p}posters add @user:example.org | {p}posters remove @user:example.org"


async def handle_posters(request: Request, *, sender: str, room_id: str, argument: str) -> None:
    """``posters`` lists them, ``posters add|remove <mxid>`` changes them.
    Run in the Profile Room whose identity it is about."""
    app = request.app
    config = app.state.config
    repository = app.state.repository
    p = config.appservice.command_prefix
    account = await repository.get_account_for_profile_room(room_id)
    if account is None:
        await notice(request, room_id, f"Run {p}posters inside a Profile Room: it is about that room's Bluesky identity.")
        return
    handle = app.state.pds.handle_of(account)
    owner = account.matrix_user_id
    posters = await list_posters(repository, account.did)
    words = argument.split()
    action = words[0].lower() if words else "list"
    if action == "list" and len(words) <= 1:
        if not posters:
            await notice(
                request, room_id, f"Only the owner ({owner}) posts as {handle} from this room. "
                f'"{p}posters add @user:example.org" lets someone else.'
            )
            return
        lines = [f"Besides the owner ({owner}), these may post as {handle} from this room:"]
        lines.extend(f"- {mxid}" for mxid in posters)
        await notice(request, room_id, "\n".join(lines))
        return
    if action not in ("add", "remove") or len(words) != 2:
        await notice(request, room_id, _usage(p))
        return
    if sender != owner and not await is_admin(app, sender):
        await notice(request, room_id, f"Only the owner of {handle} or a bridge admin can change who may post as it.")
        return
    mxid = words[1]
    if not _MXID_RE.match(mxid):
        await notice(request, room_id, f"{mxid} doesn't look like a valid MXID (e.g. @user:example.org).")
        return
    if action == "remove":
        if mxid not in posters:
            await notice(request, room_id, f'{mxid} isn\'t allowed to post as {handle}. "{p}posters" lists who is.')
            return
        await _save(repository, account.did, [poster for poster in posters if poster != mxid])
        await notice(request, room_id, f"{mxid} can no longer post as {handle}. What they already published stays.")
        return
    if mxid == owner:
        await notice(request, room_id, f"{mxid} owns {handle}, so they already post as it.")
        return
    if is_bot_user(config, mxid):
        await notice(request, room_id, f"{mxid} is a bot or a bridged account, so it can't post as {handle}.")
        return
    if mxid in posters:
        await notice(request, room_id, f"{mxid} may already post as {handle}.")
        return
    await _save(repository, account.did, [*posters, mxid])
    await invite_to_room(app, room_id, mxid)
    logger.info("%s allowed %s to post as %s", sender, mxid, account.did)
    await notice(
        request,
        room_id,
        f"Allowed {mxid} to post as {handle} from this room. Their messages here now go out to Bluesky as "
        f'{handle}, never as an identity of their own. "{p}posters remove {mxid}" stops it.',
    )
