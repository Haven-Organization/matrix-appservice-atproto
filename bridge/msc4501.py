"""MSC4501 ("Rooms as Social Media Pages") and the related proposals the
bridge speaks, kept identical to matrix-appservice-activitypub's use of
them so a client that understands one bridge's rooms understands both.

https://github.com/matrix-org/matrix-spec-proposals/pull/4501

Everything is under its proposal's UNSTABLE name: power levels and clients
match on the literal string sent, so switching to a future stable name
early would protect and mean nothing.
"""

from __future__ import annotations

from typing import Any

from bridge.bridge_info import PROTOCOL_ID

# Room type of every room the bridge creates to represent a profile: a
# local user's Profile Room and a remote account's Remote User Room. A
# room's type can't be changed after creation.
SOCIAL_PROFILE_ROOM_TYPE = "org.matrix.msc4501.social.profile"

# State event naming whose profile a room is. A room's creator can't
# answer that: the bot creates every room. Only the bot may set it (see
# SOCIAL_PROFILE_USER_ID_POWER_LEVEL) -- left at the default any moderator
# could reassign a profile out from under its owner.
SOCIAL_PROFILE_USER_ID_STATE_TYPE = "org.matrix.msc4501.social.profile_user_id"
SOCIAL_PROFILE_USER_ID_POWER_LEVEL = 100

# MSC4133 profile field on a GHOST pointing at its Remote User Room. Never
# set for a local user: a real account's profile fields are its own.
SOCIAL_PROFILE_ROOM_FIELD = "org.matrix.msc4501.social.profile_room"

# Content field relating a mirrored post to another post (which may be in
# a different room), and its relation types.
SOCIAL_RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
SOCIAL_REL_TYPE_REPOST = "org.matrix.msc4501.social.repost"
SOCIAL_REL_TYPE_REPLY = "org.matrix.msc4501.social.reply"

# On an event that wraps a related post in presentation of its own (a
# "reposted X's post" line): the related post's own text, for a client
# that would rather render that than the wrapper.
SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"

# MSC4144: lets a message the bot sends on a user's behalf (the "you
# reposted" card in their Profile Room) show as that user's own.
PER_MESSAGE_PROFILE_FIELD = "com.beeper.per_message_profile"

# On a post its owner made in another network's app, which that network's
# bridge bot shows in their Profile Room: {"user_id": owner, "network": ...}.
# See bridge.posted_elsewhere.
POSTED_ELSEWHERE_FIELD = "software.haven.posted_elsewhere"

# The event TYPE proposed in place of m.room.message for a post. Unlike
# every field above this is not additive: a client that has never heard of
# it shows nothing at all. Hence bridge.use_msc4501_post_event_type, off by
# default.
SOCIAL_POST_EVENT_TYPE = "org.matrix.msc4501.social.post"

# MSC4503 (External Protocol Handles): a ghost's real handle on the other
# network. No longer written (MSC4607 connections replace it); ghosts that
# have it keep it, as clients still read it.
EXTERNAL_HANDLE_FIELD = "org.matrix.msc4503.external_handle"

# MSC4462 (Links in Profile) under its unstable MSC4133 key, with the
# MSC4607 additions: where a ghost's account lives on the other network.
CONNECTIONS_FIELD = "fyi.cisnt.connections"
MSC4607_PREFIX = "org.matrix.msc4607."
# Room state the bridge bot sends in a ghost's room (state_key: the
# platform): its connection, keys flat beside "user_id", so a client can
# trust it as the bridge's.
VERIFIED_CONNECTION_EVENT = "software.haven.verified_connection"
# MSC4607 caps a connection's value at 200 characters.
_CONNECTION_VALUE_MAX = 200

# MSC4221 (Room Banners), under that proposal's own unstable name. Content
# mirrors m.room.avatar's: {"url": "mxc://..."}.
PROFILE_BANNER_STATE_TYPE = "page.codeberg.everypizza.room.banner"


def mirrored_post_event_type(config: Any) -> str:
    """The event type for a remote account's mirrored posts."""
    return SOCIAL_POST_EVENT_TYPE if config.bridge.use_msc4501_post_event_type else "m.room.message"


def strip_social_body_for_post_event_type(content: dict[str, Any], event_type: str) -> None:
    """MSC4501: social.body/social.formatted_body MUST NOT be set on
    social.post-typed events -- a dedicated post has no non-compliant room
    timeline to accommodate, so there's nothing for them to duplicate away
    from. Call right before sending, once ``content`` is otherwise
    finished; a no-op (safe to call unconditionally) when neither field is
    present or ``event_type`` isn't the dedicated post type."""
    if event_type == SOCIAL_POST_EVENT_TYPE:
        content.pop(SOCIAL_BODY_FIELD, None)
        content.pop(SOCIAL_FORMATTED_BODY_FIELD, None)


def social_relates_to(
    rel_type: str,
    *,
    event_id: str,
    room_id: str,
    sender: str,
    via: list[str],
    content: dict | None = None,
    content_inline: bool = False,
    displayname: str | None = None,
) -> dict:
    """A ``SOCIAL_RELATES_TO_FIELD`` value. ``sender`` (the related post's
    author's MXID) is mandatory in the MSC -- a viewer may share no room
    with them -- so callers must not build this without one.

    ``content`` is the related event's own full Matrix content, so the
    relation can be rendered without access to its room. ``content_inline``
    instead asserts that the OUTER event's content already is a copy of
    the related post -- valid only for a pure repost with no commentary of
    the reposter's own, never for a quote-post or a reply."""
    value: dict[str, Any] = {"rel_type": rel_type, "event_id": event_id, "room_id": room_id, "sender": sender, "via": via}
    if displayname:
        value["displayname"] = displayname
    if content_inline:
        value["content_inline"] = True
    elif content is not None:
        value["content"] = content
    return value


def profile_connections(config: Any, *, handle: str | None, did: str) -> list[dict]:
    """The ``CONNECTIONS_FIELD`` value for a ghost: its one Bluesky
    account, as an https link (MSC4462 clients hide other schemes) and its
    handle, or its DID when it has no valid handle."""
    valid = bool(handle) and handle != "handle.invalid"
    connection: dict[str, Any] = {
        "description": "Bluesky",
        "uri": f"https://bsky.app/profile/{handle if valid else did}",
        MSC4607_PREFIX + "platform": PROTOCOL_ID,
    }
    if config.appservice.bot_avatar_mxc:
        connection[MSC4607_PREFIX + "icon"] = config.appservice.bot_avatar_mxc
    connection[MSC4607_PREFIX + "value"] = (f"@{handle}" if valid else did)[:_CONNECTION_VALUE_MAX]
    return [connection]


# Haven's mark on a message sent in a Profile Room's chat: the sender
# meant to talk there, not to post, so no bridge publishes it.
HAVEN_CHAT_FIELD = "software.haven.social.chat"


def is_chat_message(content: dict) -> bool:
    """Whether a message is marked as chat (``HAVEN_CHAT_FIELD``), never a
    post or a reply on another network."""
    return isinstance(content, dict) and content.get(HAVEN_CHAT_FIELD) is True
