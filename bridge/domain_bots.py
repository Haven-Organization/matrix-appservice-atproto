"""Additional domains' own bots.

An entry of ``bridge.additional_domains`` with ``as_token`` and
``hs_token`` has a second appservice registration on the homeserver, whose
only user is the bot's localpart on that entry's ``matrix_server_name``
(``@bluesky:example.com``). That bot is who the users of that server name
talk to, and so do users of other homeservers whose grant puts their
identities on that domain (``users_domain_bot``). The rooms the bridge
makes for one such user alone are that bot's (``bot_for_user``,
``create_room_as``): their Profile Room, space, notifications room (the
bot DM) and the bot's seat in their chat rooms. So is a room they invite
it to, or adopt as a Profile Room. Ghosts, Remote User Rooms, the
backstage space and mirroring stay with the primary bot; the domain bot
only joins such rooms to invite its own users there (``bridge.inviting``),
and they never become its rooms.

The rooms a domain bot is in for the bridge are kept in ``bridge_state``
(``domain_bot_room:<room ID>`` -> the bot's MXID) and handed to the
Synapse client (``SynapseClient.set_room_bot``), which then does whatever
is done there as the primary bot as that bot instead, so the code acting
as the primary bot needs no change.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI

from bridge.additional_domains import AdditionalDomain
from bridge.third_party import is_third_party, may_enter_rooms

logger = logging.getLogger(__name__)

ROOM_KEY_PREFIX = "domain_bot_room:"


def domain_bot_mxid(config: Any, entry: AdditionalDomain) -> str:
    return f"@{config.appservice.bot_localpart}:{entry.matrix_server_name}"


def domain_bots(config: Any) -> dict[str, AdditionalDomain]:
    """Each additional domain that has a bot, by the bot's MXID."""
    entries = getattr(getattr(config, "bridge", None), "additional_domains", ()) or ()
    return {domain_bot_mxid(config, entry): entry for entry in entries if entry.has_bot}


def primary_bot(config: Any) -> str:
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def is_domain_bot(config: Any, user_id: str) -> bool:
    return user_id in domain_bots(config)


def domain_bot_for_user(config: Any, user_id: str) -> str | None:
    """The bot of the additional domain whose users ``user_id`` is one of,
    if that domain has one."""
    server = user_id.split(":", 1)[1].lower() if ":" in user_id else ""
    for bot, entry in domain_bots(config).items():
        if entry.matrix_server_name == server:
            return bot
    return None


async def users_domain_bot(app: FastAPI, user_id: str) -> str | None:
    """The domain bot ``user_id`` talks to: their homeserver's
    (``domain_bot_for_user``), or for a user of another homeserver with a
    grant (``may_enter_rooms``: a ``matrix-only`` one too), the bot of the
    additional domain their grant puts them on (``HandleDomains.user_domain``).
    ``None``: the primary bot. That bot invites a ``matrix-only`` user, but
    their welcome and notifications room are gated on ``may_use_bridge``
    elsewhere, which they fail."""
    config = app.state.config
    own = domain_bot_for_user(config, user_id)
    if own is not None:
        return own
    policy = getattr(app.state, "handle_policy", None)
    if policy is None or not is_third_party(config, user_id) or not await may_enter_rooms(app, user_id):
        return None
    domain = policy.user_domain(user_id)
    return next((bot for bot, entry in domain_bots(config).items() if entry.domain == domain), None)


async def bot_for_user(app: FastAPI, user_id: str) -> str:
    """The bot that runs the rooms the bridge makes for ``user_id`` alone
    (Profile Room, space, notifications room, its seat in their chat
    rooms): their domain bot (``users_domain_bot``), else the primary bot."""
    return await users_domain_bot(app, user_id) or primary_bot(app.state.config)


async def create_room_as(app: FastAPI, creator: str, **kwargs: Any) -> str:
    """Create a room as ``creator`` (see ``bot_for_user``). A domain bot's
    room is recorded as its own at once, so whatever is then done there
    "as the bot" is done as that bot, and the primary bot never needs to
    be in it."""
    room_id = await app.state.synapse.create_room(as_user_id=creator, **kwargs)
    if creator != primary_bot(app.state.config):
        await record_room(app, room_id, creator)
    return room_id


def hs_tokens(config: Any) -> list[str]:
    """The hs_tokens of the domain bots' registrations."""
    return [entry.hs_token for entry in domain_bots(config).values()]


def _client_hook(app: FastAPI, name: str):
    # A stand-in homeserver client (tests) may not know about domain bots.
    return getattr(app.state.synapse, name, None)


async def load(app: FastAPI) -> None:
    """Give the Synapse client the domain bots' tokens and rooms."""
    config = app.state.config
    set_bots = _client_hook(app, "set_domain_bots")
    if set_bots is None:
        return
    primary = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    bots = domain_bots(config)
    set_bots(primary, {bot: entry.as_token for bot, entry in bots.items()})
    for key, bot in (await app.state.repository.list_values(ROOM_KEY_PREFIX)).items():
        if bot in bots:
            app.state.synapse.set_room_bot(key[len(ROOM_KEY_PREFIX):], bot)


def room_bot(app: FastAPI, room_id: str) -> str | None:
    """The domain bot acting for the primary bot in ``room_id``, if any."""
    get = _client_hook(app, "room_bot")
    return get(room_id) if get is not None else None


def acting_bot(app: FastAPI, room_id: str) -> str:
    """Who the bridge's bot is in ``room_id``: its domain bot, if it has
    one, else the primary bot. For reading the room's state about the bot
    (its power level, what it sent), where acting "as the primary bot"
    would look for the wrong user."""
    return room_bot(app, room_id) or primary_bot(app.state.config)


async def record_room(app: FastAPI, room_id: str, bot: str) -> None:
    """``bot`` is in ``room_id`` for the bridge: act as it there."""
    await app.state.repository.set_value(ROOM_KEY_PREFIX + room_id, bot)
    set_room = _client_hook(app, "set_room_bot")
    if set_room is not None:
        set_room(room_id, bot)


async def forget_room(app: FastAPI, room_id: str) -> None:
    """The primary bot acts in ``room_id`` again."""
    await app.state.repository.delete_value(ROOM_KEY_PREFIX + room_id)
    set_room = _client_hook(app, "set_room_bot")
    if set_room is not None:
        set_room(room_id, None)
