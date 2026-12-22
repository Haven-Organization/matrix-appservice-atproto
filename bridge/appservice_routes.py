"""Matrix Application Service transaction receiver.

This is the homeserver -> bridge half of the AS API: Synapse PUTs batches
of Matrix room events here whenever something happens in a room the bot is
a member of, authenticating itself with the shared ``hs_token`` from the
registration file (or that of an additional domain bot's registration,
see ``bridge.domain_bots``: a room both bots are in has its events sent
once for each, and they are handled once).

It authenticates, skips events it has already handled (Synapse resends a
transaction on timeout/error; remembered by event ID, persisted, so safe
across a restart of either side), swaps an encrypted file already decrypted
once for its plaintext copy, then for each event tries, in order: accepting
an invite extended to the bot; a confirmation of an encrypted file's prompt,
or another bridge's decrypted copy of one (see ``bridge.encrypted_media``); a ghost
being invited to a room to start a chat; a local user joining a room the
bridge manages for them (which files it in their space) or leaving a
Remote User Room (which unfollows); a redaction (of a chat message, or of
an event records were made from); a Profile Room's name, topic, avatar or
banner changing; an edit of an already-published Profile Room post (see
``bridge.edit_bridge``); a "confirm" reply to a Danger Zone warning (see
``bridge.danger``); a command addressed to the bot (see
``bridge.commands``); a message in a chat room (see ``bridge.chat``); a
like or repost reaction, or a reply, to a post (see
``bridge.interactions``); a repost card another bridge left in a Profile
Room (see ``bridge.repost_cards``); and publishing the owner's message in a Profile
Room (see ``bridge.profile_posts``). The first handler to claim an event ends its
processing.

With the bot's encryption on (``bridge.encryption``, see ``bridge.e2ee``),
each transaction's room keys and device updates go to it first, and an
encrypted message it can decrypt only goes to the "confirm" and command
handlers: nothing from an encrypted room is ever published.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from bridge.chat import (
    maybe_handle_chat_redaction,
    maybe_send_chat_message,
    maybe_send_chat_reaction,
    maybe_start_chat_from_invite,
)
from bridge.repost_cards import maybe_publish_repost_card
from bridge.commands import bot_mxid, is_bot_user, is_own_bot, maybe_handle_command, notice
from bridge.danger import maybe_handle_confirmation
from bridge.domain_bots import domain_bots, forget_room, hs_tokens, record_room, room_bot, users_domain_bot
from bridge.edit_bridge import maybe_publish_edit
from bridge.converted_video import maybe_handle_converted_video
from bridge.encrypted_media import done_handling as encrypted_media_done
from bridge.encrypted_media import handling as encrypted_media_handling
from bridge.encrypted_media import maybe_handle_encrypted_media
from bridge.encrypted_media import resolve as resolve_encrypted_media
from bridge.interactions import maybe_handle_reaction, maybe_publish_reply
from bridge.inviting import maybe_resync_invite_level
from bridge.global_profile_sync import maybe_grant_sibling_power, maybe_handle_owner_profile_change
from bridge.membership import maybe_handle_join, maybe_handle_knock, maybe_handle_leave
from bridge.profile_posts import maybe_handle_profile_room_state, maybe_handle_redaction, maybe_publish_profile_post
from bridge.synapse_client import SynapseError
from bridge.third_party import may_use_bridge

logger = logging.getLogger(__name__)

router = APIRouter()

_EMPTY_JSON_RESPONSE_KWARGS = {"status_code": 200, "content": "{}", "media_type": "application/json"}

# Events being handled right now. The same event can come in two
# transactions at once (one per registration): it is only marked processed
# once handled, so the second must not start on it meanwhile.
_in_flight: set[str] = set()


def _check_hs_token(request: Request, authorization: str | None, access_token: str | None) -> None:
    """Verify the request is from our homeserver. Synapse presents hs_token
    as a Bearer header, or (older versions) an ``access_token`` query
    parameter: the primary registration's, or an additional domain bot's."""
    config = request.app.state.config
    presented = ""
    if authorization and authorization.lower().startswith("bearer "):
        presented = authorization[len("bearer ") :]
    elif access_token:
        presented = access_token
    # Every token is compared, so the time taken says nothing about which matched.
    matched = False
    for expected in (config.appservice.hs_token, *hs_tokens(config)):
        matched |= hmac.compare_digest(presented.encode(), expected.encode())
    if not presented or not matched:
        raise HTTPException(status_code=403, detail="Invalid or missing hs_token")


async def _taken_over(request: Request, room_id: str) -> bool:
    """Whether the primary bot, invited into ``room_id``, takes it over
    from the domain bot acting there: not in a room that domain bot made,
    or a Profile Room or space, where the primary bot would lack the power
    to act (``bridge.domain_bots``)."""
    app = request.app
    domain_bot = room_bot(app, room_id)
    repository = app.state.repository
    if await repository.get_account_for_profile_room(room_id) is not None:
        return False
    if await repository.get_space_owner(room_id) is not None:
        return False
    try:
        state = await app.state.synapse.get_full_state(room_id, as_user_id=domain_bot)
    except SynapseError:
        return True
    creator = next(
        (e.get("sender") for e in state if isinstance(e, dict) and e.get("type") == "m.room.create"
         and e.get("state_key") == ""),
        None,
    )
    return creator != domain_bot


async def maybe_accept_invite(request: Request, event: dict) -> bool:
    """Returns True if this was an invite to the bot, or to an additional
    domain's bot (joined, if possible).

    Without this the bot is invited into rooms but never joins them -- and
    Synapse only pushes events for rooms where one of the bridge's users is
    actually a member.
    """
    if event.get("type") != "m.room.member":
        return False
    content = event.get("content") or {}
    config = request.app.state.config
    bot = bot_mxid(config)
    invited = event.get("state_key")
    if content.get("membership") != "invite" or (invited != bot and invited not in domain_bots(config)):
        return False
    room_id = event.get("room_id", "")
    inviter = event.get("sender", "")
    synapse = request.app.state.synapse
    if invited != bot:
        if _from_the_bridge(config, inviter):
            # Let in to invite its own users (see bridge.inviting): silently.
            await _join_for_the_bridge(request, room_id, invited, inviter)
            return True
        if not await _join_as_domain_bot(request, room_id, invited, inviter):
            return True
    else:
        if room_bot(request.app, room_id):
            if not await _taken_over(request, room_id):
                # The domain bot keeps acting there: the bot only joins, as
                # itself (a plain join would be made as that domain bot).
                try:
                    await synapse.join_room(room_id, as_user_id=bot, as_itself=True)
                except SynapseError:
                    logger.warning("Could not join %s on invite from %s", room_id, inviter, exc_info=True)
                return True
            # The primary bot is in it from now on, and acts as itself.
            await forget_room(request.app, room_id)
        try:
            await synapse.join_room(room_id, as_user_id=bot)
        except SynapseError:
            logger.warning("Could not join %s on invite from %s", room_id, inviter, exc_info=True)
            return True

    # A real local person, not a ghost inviting the bot into a chat room.
    is_local = not is_bot_user(config, inviter) and await may_use_bridge(request.app, inviter)
    if invited != bot and await users_domain_bot(request.app, inviter) != invited:
        # An additional domain's bot is there for that domain's users only
        # (those a grant puts there included); anyone else gets what
        # someone who may not use the bridge gets.
        is_local = False
    try:
        # With bot encryption on (bridge.e2ee), an encrypted room works fine
        # for the primary bot; an additional domain's bot has no device.
        encrypted = not (invited == bot and getattr(request.app.state, "e2ee", None) is not None) and (
            await synapse.get_room_state(room_id, "m.room.encryption", as_user_id=bot) is not None
        )
    except SynapseError:
        encrypted = False
    if encrypted:
        # Without bot encryption the bridge can't read an encrypted room,
        # and clients commonly create direct chats encrypted by default.
        await notice(
            request,
            room_id,
            "This room is encrypted, so I can't read anything said in it. "
            "Please invite me to a new room with encryption turned off.",
        )
    elif content.get("is_direct") and is_local:
        prefix = config.appservice.command_prefix
        await notice(
            request, room_id, f'Hi! Say "{prefix}help" to see what I can do, or "{prefix}create profile" to get started.'
        )
    return True


def _from_the_bridge(config: Any, sender: str) -> bool:
    """The primary bot, another of this bridge's bots, or one of its ghosts
    (of the primary server name)."""
    if is_own_bot(config, sender):
        return True
    localpart, _, server = sender.partition(":")
    return localpart.startswith(f"@{config.appservice.user_prefix}") and server == config.synapse.server_name


async def _join_for_the_bridge(request: Request, room_id: str, domain_bot: str, inviter: str) -> None:
    """A domain bot invited by the bridge itself, so it can invite its own
    users there (``bridge.inviting``, which may have joined it already): it
    joins without a word and never leaves. The room is not recorded as the
    domain bot's here, so the primary bot keeps acting as itself there; a
    chat room made for one of its users is recorded where it is made
    (``bridge.chat.ensure_chat_room``)."""
    try:
        await request.app.state.synapse.join_room(room_id, as_user_id=domain_bot)
    except SynapseError:
        logger.info("Could not join %s as %s on invite from %s", room_id, domain_bot, inviter, exc_info=True)


async def _joined_already(request: Request, room_id: str, user_id: str) -> bool:
    try:
        member = await request.app.state.synapse.get_room_state(room_id, "m.room.member", user_id, as_user_id=user_id)
    except SynapseError:
        return False  # not readable before joining
    return (member or {}).get("membership") == "join"


async def _join_as_domain_bot(request: Request, room_id: str, domain_bot: str, inviter: str) -> bool:
    """Join ``room_id`` as ``domain_bot`` and make it the bot there,
    unless the primary bot is in it already (a room the bridge manages,
    say): then it leaves again, and the primary bot stays the one that
    answers, unless it had joined before this invite (to invite its own
    users there, see ``bridge.inviting``). True if it is the bot there now."""
    synapse = request.app.state.synapse
    was_joined = await _joined_already(request, room_id, domain_bot)
    try:
        await synapse.join_room(room_id, as_user_id=domain_bot)
    except SynapseError:
        logger.warning("Could not join %s as %s on invite from %s", room_id, domain_bot, inviter, exc_info=True)
        return False
    primary = bot_mxid(request.app.state.config)
    try:
        members = await synapse.get_joined_members(room_id, as_user_id=domain_bot)
    except SynapseError:
        members = []
    if primary in members:
        if was_joined:
            return False
        try:
            await synapse.leave_room(room_id, as_user_id=domain_bot)
        except SynapseError:
            logger.info("Could not leave %s as %s", room_id, domain_bot, exc_info=True)
        return False
    await record_room(request.app, room_id, domain_bot)
    return True


async def handle_event(request: Request, event: dict[str, Any]) -> None:
    """Handle one event: an encrypted file already decrypted once is swapped
    for its plaintext copy first (see ``bridge.encrypted_media``)."""
    event = await resolve_encrypted_media(request, event)
    token = encrypted_media_handling(event)
    try:
        await _handle_event(request, event)
    finally:
        encrypted_media_done(token)


async def _handle_event(request: Request, event: dict[str, Any]) -> None:
    """Give ``event`` to the first handler that claims it."""
    # In the background, claiming nothing: a person's membership change is
    # when a room's invite level is brought into line (see bridge.inviting).
    maybe_resync_invite_level(request.app, event)
    if await maybe_accept_invite(request, event):
        return
    # Before anything that could publish or answer it: a confirmation of an
    # encrypted file's prompt, or another bridge's decrypted copy of one.
    if await maybe_handle_encrypted_media(request, event):
        return
    # Another bridge's video converted to MP4 (see bridge.converted_video).
    if await maybe_handle_converted_video(request, event):
        return
    if await maybe_start_chat_from_invite(request, event):
        return
    if await maybe_handle_knock(request, event):
        return
    if await maybe_handle_join(request, event):
        return
    if await maybe_handle_leave(request, event):
        return
    if await maybe_handle_owner_profile_change(request.app, event):
        return
    if await maybe_grant_sibling_power(request.app, event):
        return
    if await maybe_handle_chat_redaction(request, event):
        return
    if await maybe_handle_redaction(request, event):
        return
    if await maybe_publish_edit(request, event):
        return
    if await maybe_handle_profile_room_state(request, event):
        return
    # Before commands and posting: a bare "confirm" is recognized
    # by what it replies to, not by a prefix or a tag.
    if await maybe_handle_confirmation(request, event):
        return
    if await maybe_handle_command(request, event):
        return
    if await maybe_send_chat_message(request, event):
        return
    if await maybe_send_chat_reaction(request, event):
        return
    if await maybe_handle_reaction(request, event):
        return
    if await maybe_publish_repost_card(request, event):
        return
    if await maybe_publish_reply(request, event):
        return
    await maybe_publish_profile_post(request, event)


async def _dispatch_decrypted_event(request: Request, event: dict[str, Any]) -> None:
    """A message the bot decrypted (``bridge.e2ee``, when
    ``bridge.encryption`` is on). Only what's addressed to the bot runs:
    "confirm" replies to its own warnings, then commands. Nothing from an
    encrypted room is ever published, so chats, reactions, replies, posts,
    redactions and encrypted-file confirmations are skipped."""
    for handler in (maybe_handle_confirmation, maybe_handle_command):
        if await handler(request, event):
            return


async def dispatch_late_decrypted(app: Any, event: dict[str, Any]) -> None:
    """``bridge.e2ee``'s ``on_late_decrypt``: an encrypted event whose room
    key only arrived in a later transaction. Already marked processed (as
    the encrypted event it arrived as), so it runs once, here."""
    from starlette.requests import Request as StarletteRequest

    request = StarletteRequest({"type": "http", "app": app, "method": "PUT", "path": "/", "headers": []})
    try:
        await _dispatch_decrypted_event(request, event)
    except Exception:
        logger.exception("Error handling late-decrypted event %s in %s", event.get("event_id"), event.get("room_id"))


async def _maybe_decrypt(request: Request, event: dict[str, Any]) -> dict[str, Any] | None:
    """``event`` decrypted when the bot's encryption is on and it's an
    encrypted message from someone else in a room the bot is in."""
    e2ee = getattr(request.app.state, "e2ee", None)
    if e2ee is None or event.get("type") != "m.room.encrypted" or event.get("sender") == e2ee.bot_mxid:
        return None
    return await e2ee.decrypt(event)


async def _handle_transaction(
    request: Request, txn_id: str, authorization: str | None, access_token: str | None
) -> Response:
    _check_hs_token(request, authorization, access_token)
    repository = request.app.state.repository

    try:
        body: dict[str, Any] = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Malformed transaction body: {exc}") from exc

    e2ee = getattr(request.app.state, "e2ee", None)
    if e2ee is not None:
        # Room keys and device updates first, so this transaction's own
        # encrypted events can already be decrypted below.
        await e2ee.handle_transaction(body)

    for event in body.get("events", []):
        # Deduplicated by event, not by txnId: Synapse on SQLite numbers its
        # transactions from 1 again after a restart, so a repeated txnId can
        # carry new events. A resent transaction also gets the events that
        # weren't handled before the bridge stopped.
        # The same event also comes once per registration whose users are
        # in the room (the primary one and an additional domain bot's):
        # whichever transaction gets to it first handles it.
        event_id = event.get("event_id")
        if event_id in _in_flight:
            logger.debug("Ignoring event %s in transaction %s: being handled already", event_id, txn_id)
            continue
        if event_id:
            _in_flight.add(event_id)
        try:
            if event_id and await repository.has_processed_event(event_id):
                logger.debug("Ignoring already-processed event %s in transaction %s", event_id, txn_id)
                continue
            try:
                decrypted = await _maybe_decrypt(request, event) if e2ee is not None else None
                if decrypted is not None:
                    await _dispatch_decrypted_event(request, decrypted)
                else:
                    await handle_event(request, event)
            except Exception:
                logger.exception(
                    "Error handling event %s (%s) in %s", event_id, event.get("type"), event.get("room_id")
                )
            if event_id:
                await repository.mark_event_processed(event_id)
        finally:
            _in_flight.discard(event_id)

    return Response(**_EMPTY_JSON_RESPONSE_KWARGS)


@router.put("/_matrix/app/v1/transactions/{txn_id}")
async def put_transaction_v1(
    request: Request,
    txn_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    return await _handle_transaction(request, txn_id, authorization, access_token)


@router.put("/transactions/{txn_id}")
async def put_transaction_legacy(
    request: Request,
    txn_id: str,
    authorization: str | None = Header(default=None),
    access_token: str | None = Query(default=None),
) -> Response:
    """Unprefixed pre-v1 path, kept for compatibility with older homeserver configs."""
    return await _handle_transaction(request, txn_id, authorization, access_token)
