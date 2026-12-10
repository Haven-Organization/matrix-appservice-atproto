"""Posts a Profile Room's owner made in another network's app.

When the owner of a Profile Room shared with another bridge posts from
that network's own app (a Nostr client, say), that bridge shows the post
in the room as its bot, on the owner's behalf
(``com.beeper.per_message_profile``), marked
``software.haven.posted_elsewhere: {"user_id": <owner>, "network": ...}``.
With ``bridge.posts_from_other_apps`` on, this bridge publishes such a
post (or reply) too, as if the owner had posted it from Matrix.

Only the sibling bridges' bots, listed by exact MXID in
``appservice.other_bot_users``, are trusted to say so: only that
appservice can send as its bot. The marker from anyone else (a user, a
ghost of another bridge, this bridge's own bot or ghosts) means nothing.
A per-message profile alone is no such sign either: the bridges put one
on reactions, repost cards and much else.
"""

from __future__ import annotations

from typing import Any

from bridge.commands import is_bridge_user
from bridge.msc4501 import PER_MESSAGE_PROFILE_FIELD, POSTED_ELSEWHERE_FIELD
from bridge.repository import Account


def posted_elsewhere_by(config: Any, event: dict, owner_mxid: str) -> bool:
    """Whether ``event`` is a post ``owner_mxid`` made in another network's
    app, as shown by a trusted sibling bridge's bot. The caller has
    established that the event's room is ``owner_mxid``'s Profile Room."""
    if not config.bridge.posts_from_other_apps:
        return False
    if event.get("type") != "m.room.message":
        return False
    sender = event.get("sender")
    if not isinstance(sender, str) or sender not in config.appservice.other_bot_users:
        return False  # exact MXIDs only: never a pattern, a ghost or a user
    if is_bridge_user(config, sender):
        return False  # this bridge's own bots and ghosts, even if listed
    if not isinstance(owner_mxid, str) or not owner_mxid or sender == owner_mxid:
        return False
    content = event.get("content")
    if not isinstance(content, dict):
        return False
    marker = content.get(POSTED_ELSEWHERE_FIELD)
    if not isinstance(marker, dict) or not isinstance(marker.get("user_id"), str) or marker["user_id"] != owner_mxid:
        return False
    profile = content.get(PER_MESSAGE_PROFILE_FIELD)
    if not isinstance(profile, dict) or profile.get("id") != owner_mxid:
        return False
    # New posts and replies only, never an edit.
    if "m.new_content" in content:
        return False
    relates_to = content.get("m.relates_to")
    if isinstance(relates_to, dict) and relates_to.get("rel_type") == "m.replace":
        return False
    return True


async def posted_elsewhere_owner(app: Any, event: dict) -> Account | None:
    """The identity whose Profile Room ``event`` is in, if it is that
    identity owner's post made in another network's app
    (``posted_elsewhere_by``), else ``None``."""
    content = event.get("content")
    if not isinstance(content, dict) or POSTED_ELSEWHERE_FIELD not in content:
        return None
    if event.get("sender") not in app.state.config.appservice.other_bot_users:
        return None
    account = await app.state.repository.get_account_for_profile_room(event.get("room_id", ""))
    if account is None or not posted_elsewhere_by(app.state.config, event, account.matrix_user_id):
        return None
    return account
