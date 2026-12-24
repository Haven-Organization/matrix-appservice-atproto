"""Bridge-info state events: marking a room as bridged, and to what.

Every Profile Room and Remote User Room carries a state event naming the
bridge, the protocol and the specific ATProto account the room represents,
so bridge-aware clients can show that provenance instead of the room
looking like an ordinary one. Same shape as matrix-appservice-activitypub's.

Sent under both the current ``m.bridge`` type (MSC2346) and the legacy
``uk.half-shot.bridge`` type it was renamed from: Element Web's room
settings "Bridges" tab still only reads the legacy one.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI

from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

_EVENT_TYPES = ("m.bridge", "uk.half-shot.bridge")
PROTOCOL_ID = "atproto"
PROTOCOL_DISPLAY_NAME = "AT Protocol"


async def send_bridge_info(app: FastAPI, *, room_id: str, did: str, tidy: bool = False) -> None:
    """Tag ``room_id`` as bridged to the account ``did``. Best-effort: the
    room is fully usable without it. Safe to repeat: state that already
    says this is left alone."""
    config = app.state.config
    bot = f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"
    # The channel is only its ID: a name or avatar here would go stale,
    # and keeping it current costs state events on every profile edit.
    channel: dict = {"id": did}
    protocol: dict = {"id": PROTOCOL_ID, "displayname": PROTOCOL_DISPLAY_NAME}
    if config.appservice.bot_avatar_mxc:
        # The bot's own avatar doubles as the protocol's icon.
        protocol["avatar_url"] = config.appservice.bot_avatar_mxc
    content = {"bridgebot": bot, "creator": bot, "protocol": protocol, "channel": channel}
    state_key = f"{PROTOCOL_ID}://{did}"
    for event_type in _EVENT_TYPES:
        try:
            current = await app.state.synapse.get_room_state(room_id, event_type, state_key, as_user_id=bot)
            if _same(current, content, tidy=tidy):
                continue
            await app.state.synapse.send_state_event(room_id, event_type, content, as_user_id=bot, state_key=state_key)
        except SynapseError:
            logger.info("Could not set %s state event in %s", event_type, room_id, exc_info=True)


def _same(current: dict | None, content: dict, *, tidy: bool = False) -> bool:
    """Whether ``current`` already says what ``content`` does. A channel
    name or avatar left by older versions doesn't count as a difference:
    rewriting every room just to drop them would be the noise they cost.
    With ``tidy`` (a profile change, which sends state to the room anyway)
    they do: that is when a stale name would start to mislead."""
    if not current:
        return False
    if tidy:
        return current == content
    channel = {k: v for k, v in (current.get("channel") or {}).items() if k not in ("displayname", "avatar_url")}
    return {**current, "channel": channel} == content


async def refresh_all_bridge_info(app: FastAPI) -> None:
    """Make sure every existing Profile Room and Remote User Room carries
    current bridge info: run at startup, so rooms made before this
    existed (or before the bot's avatar was configured) get it too."""
    repository = app.state.repository
    rooms = [(a.profile_room_id, a.did) for a in await repository.list_accounts() if a.profile_room_id]
    rooms += [(r.room_id, r.did) for r in await repository.list_remote_accounts()]
    for room_id, did in rooms:
        await send_bridge_info(app, room_id=room_id, did=did)
