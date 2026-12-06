"""Adds the bridge's room widget (the web UI served by ``bridge.widget``) to
a room as a state event, as matrix-appservice-activitypub does: on the
``widget`` command, and whenever the bridge creates a local user's Profile
Room or notifications room. No other room gets it by itself.

Each room is given the widget once. ``add_bridge_widget`` records that it
did (``widget_added:<room>``) so the startup pass (``add_missing_widgets``)
can give it to rooms made before the widget existed without putting it
back into a room whose members removed it.

The widget loads from the address of its room owner's domain (the
primary's, or an additional domain's for that domain's users), as in the
other two bridges. The same startup pass moves a widget already in a
room onto that address if it loads from another one.
"""

from __future__ import annotations

import logging
import uuid

from fastapi import FastAPI

from bridge.synapse_client import SynapseError

logger = logging.getLogger(__name__)

# Sent under both the current ``m.widget`` type and the legacy
# ``im.vector.modular.widgets`` type it superseded: clients vary in which
# they look for (the same reasoning as the dual m.bridge/uk.half-shot.bridge
# bridge info).
WIDGET_STATE_TYPES = ("m.widget", "im.vector.modular.widgets")
WIDGET_NAME = "Bluesky"


def _bot(app: FastAPI) -> str:
    config = app.state.config
    return f"@{config.appservice.bot_localpart}:{config.synapse.server_name}"


def _mark_key(room_id: str) -> str:
    return f"widget_added:{room_id}"


def _base_url(app: FastAPI, owner: str) -> str:
    """Where ``owner``'s widget loads from: their domain's address."""
    policy = getattr(app.state, "handle_policy", None)
    own = policy.base_url_for_user(owner) if policy is not None and owner else None
    return own or app.state.config.bridge.public_base_url


async def add_bridge_widget(app: FastAPI, room_id: str, owner: str = "") -> bool:
    """Add the widget to ``room_id`` as the bot, loaded from the address of
    ``owner``'s domain (default: the primary). A fresh widget ID every
    call, so running it in a room that already has one adds a second
    rather than doing nothing. Returns whether it worked; never raises."""
    config = app.state.config
    synapse = app.state.synapse
    bot = _bot(app)
    widget_id = f"atproto-bridge-{uuid.uuid4().hex[:12]}"
    content = {
        "type": "m.custom",
        "url": (
            f"{_base_url(app, owner)}/widget"
            f"?matrix_user_id=$matrix_user_id&theme=$theme&widgetId={widget_id}"
        ),
        "name": WIDGET_NAME,
        "data": {"title": WIDGET_NAME},
    }
    if config.appservice.bot_avatar_mxc:
        # What Element shows as the widget's icon in its widget list.
        content["avatar_url"] = config.appservice.bot_avatar_mxc
    ok = True
    for state_type in WIDGET_STATE_TYPES:
        try:
            await synapse.send_state_event(room_id, state_type, content, state_key=widget_id, as_user_id=bot)
        except SynapseError as exc:
            ok = False
            logger.warning("Could not add widget (%s) to %s: %s", state_type, room_id, exc)
    if ok:
        await app.state.repository.set_value(_mark_key(room_id), widget_id)
    return ok


async def _managed_rooms(app: FastAPI) -> list[tuple[str, str]]:
    """The rooms that get the widget by themselves, with their owners: each
    local user's Profile Room and notifications room."""
    repository = app.state.repository
    rooms: dict[str, str] = {}
    for account in await repository.list_accounts():
        if account.profile_room_id:
            rooms.setdefault(account.profile_room_id, account.matrix_user_id)
        notifications = await repository.get_notifications_room(account.matrix_user_id)
        if notifications:
            rooms.setdefault(notifications, account.matrix_user_id)
    return list(rooms.items())


async def _move_widget(app: FastAPI, room_id: str, widget_id: str, owner: str) -> bool:
    """Point the widget ``widget_id`` in ``room_id`` at ``owner``'s domain's
    address if it loads from another of this bridge's addresses. A widget
    its room removed (empty state) is left alone. Returns whether it moved."""
    synapse = app.state.synapse
    bot = _bot(app)
    base = _base_url(app, owner)
    policy = getattr(app.state, "handle_policy", None)
    ours = [app.state.config.bridge.public_base_url, *(policy.additional_base_urls if policy is not None else [])]
    moved = False
    for state_type in WIDGET_STATE_TYPES:
        try:
            content = await synapse.get_room_state(room_id, state_type, widget_id, as_user_id=bot)
        except SynapseError as exc:
            logger.info("Could not read widget (%s) in %s: %s", state_type, room_id, exc)
            continue
        url = str((content or {}).get("url") or "")
        old = next((b for b in ours if url.startswith(b + "/widget")), None)
        if old is None or old == base:
            continue
        try:
            await synapse.send_state_event(
                room_id, state_type, {**content, "url": base + url[len(old):]}, state_key=widget_id, as_user_id=bot
            )
            moved = True
        except SynapseError as exc:
            logger.warning("Could not move widget (%s) in %s: %s", state_type, room_id, exc)
    return moved


async def add_missing_widgets(app: FastAPI) -> None:
    """At startup: give the widget to each of those rooms that has never
    had it, and move one that loads from another domain's address onto
    its owner's."""
    repository = app.state.repository
    added = moved = 0
    for room_id, owner in await _managed_rooms(app):
        widget_id = await repository.get_value(_mark_key(room_id))
        if widget_id is None:
            if await add_bridge_widget(app, room_id, owner):
                added += 1
        elif await _move_widget(app, room_id, widget_id, owner):
            moved += 1
    if added:
        logger.info("Added the room widget to %d existing room(s)", added)
    if moved:
        logger.info("Moved the room widget to its owner's domain in %d room(s)", moved)
