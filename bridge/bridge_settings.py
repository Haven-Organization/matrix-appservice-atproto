"""Bridge-wide settings that bridge admins can change from the widget's
Admin -> Settings page, as matrix-appservice-activitypub does.

A change is stored in the generic ``bridge_state`` table under
``setting:<dotted.key>`` and folded over ``config.yaml``'s values into one
``BridgeConfig``: ``app.state.config``, which every read site keeps using
as before. ``app.state.base_config`` is what the file says, never changed.

Every field of ``bridge.config`` is registered here, including the ones
only the file can set (``editable=False``) and the secrets
(``sensitive=True``, whose value is never read or sent anywhere by this
module), so the Settings page also documents every setting.

A setting may only be editable if changing it takes effect without a
restart: either it is read afresh wherever it is used, or
``refresh_effective_config`` re-applies it. Anything captured once at
startup that can't be re-applied is ``editable=False``.

``bridge.allow_db_setting_overrides`` switches the whole mechanism off. It
is read from the file config only, in ``effective_config`` and in the
widget routes before they call ``apply_override``/``clear_override``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable

from fastapi import FastAPI

from bridge.additional_domains import AdditionalDomain
from bridge.config import BridgeConfig
from bridge.repository import BridgeRepository

logger = logging.getLogger(__name__)

# Key prefix of a stored override in bridge_state. A setting key never
# ends in ":<did>", so deleting an account's state never touches these.
KEY_PREFIX = "setting:"

_MXID_RE = re.compile(r"@[^:\s]+:\S+")


class SettingError(Exception):
    """An unknown key, a key only the config file can set, or a value that
    doesn't validate. The message is safe to show; callers answer 400."""


@dataclass(frozen=True)
class BridgeSettingDefinition:
    key: str  # dotted, e.g. "bridge.quote_import_policy": the stored key and API id
    section: str  # attribute name on BridgeConfig, e.g. "bridge", "atproto"
    field_name: str  # attribute within that section; dotted for a nested one ("postgres.dsn")
    label: str
    description: str  # 1-3 sentences, shown in the admin UI
    value_type: str  # "bool" | "int" | "float" | "str" | "enum" | "list_str"
    enum_choices: tuple[str, ...] | None
    editable: bool  # False: config.yaml only, still registered so it is documented
    sensitive: bool  # True: the value is never read or serialized, editable or not
    parse: Callable[[Any], Any]  # incoming JSON value -> validated native value; raises SettingError
    serialize: Callable[[Any], str]  # native value -> stored text
    deserialize: Callable[[str], Any]  # stored text -> native value


def _get_value(config: BridgeConfig, definition: BridgeSettingDefinition) -> Any:
    value: Any = getattr(config, definition.section)
    for part in definition.field_name.split("."):
        value = getattr(value, part)
    return value


def _replace_path(obj: Any, path_parts: list[str], value: Any) -> Any:
    if len(path_parts) == 1:
        return dataclasses.replace(obj, **{path_parts[0]: value})
    child = getattr(obj, path_parts[0])
    return dataclasses.replace(obj, **{path_parts[0]: _replace_path(child, path_parts[1:], value)})


def _with_value(config: BridgeConfig, definition: BridgeSettingDefinition, value: Any) -> BridgeConfig:
    section_obj = getattr(config, definition.section)
    new_section_obj = _replace_path(section_obj, definition.field_name.split("."), value)
    return dataclasses.replace(config, **{definition.section: new_section_obj})


# -- per-type factories ---------------------------------------------------------


def _bool_field(
    key: str, section: str, field_name: str, label: str, description: str,
    *, editable: bool = True, sensitive: bool = False,
) -> BridgeSettingDefinition:
    def _parse(value: Any) -> bool:
        if not isinstance(value, bool):
            raise SettingError(f'"{key}" must be true or false.')
        return value

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="bool", enum_choices=None, editable=editable, sensitive=sensitive,
        parse=_parse, serialize=lambda v: "true" if v else "false", deserialize=lambda raw: raw == "true",
    )


def _int_field(
    key: str, section: str, field_name: str, label: str, description: str,
    *, editable: bool = True, sensitive: bool = False, minimum: int | None = None, maximum: int | None = None,
) -> BridgeSettingDefinition:
    def _parse(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise SettingError(f'"{key}" must be a whole number.')
        if minimum is not None and value < minimum:
            raise SettingError(f'"{key}" must be at least {minimum}.')
        if maximum is not None and value > maximum:
            raise SettingError(f'"{key}" must be at most {maximum}.')
        return value

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="int", enum_choices=None, editable=editable, sensitive=sensitive,
        parse=_parse, serialize=str, deserialize=int,
    )


def _float_field(
    key: str, section: str, field_name: str, label: str, description: str,
    *, editable: bool = True, sensitive: bool = False, minimum: float | None = None, maximum: float | None = None,
) -> BridgeSettingDefinition:
    def _parse(value: Any) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SettingError(f'"{key}" must be a number.')
        parsed = float(value)
        if minimum is not None and parsed < minimum:
            raise SettingError(f'"{key}" must be at least {minimum}.')
        if maximum is not None and parsed > maximum:
            raise SettingError(f'"{key}" must be at most {maximum}.')
        return parsed

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="float", enum_choices=None, editable=editable, sensitive=sensitive,
        parse=_parse, serialize=str, deserialize=float,
    )


def _str_field(
    key: str, section: str, field_name: str, label: str, description: str,
    *, editable: bool = True, sensitive: bool = False, nullable: bool = False, allow_empty: bool = True,
) -> BridgeSettingDefinition:
    def _parse(value: Any) -> str | None:
        if value is None:
            if nullable:
                return None
            raise SettingError(f'"{key}" can\'t be empty.')
        if not isinstance(value, str):
            raise SettingError(f'"{key}" must be text.')
        value = value.strip()
        if value == "":
            if nullable:
                return None
            if not allow_empty:
                raise SettingError(f'"{key}" can\'t be empty.')
        return value

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="str", enum_choices=None, editable=editable, sensitive=sensitive,
        parse=_parse,
        serialize=lambda v: v or "",
        deserialize=(lambda raw: raw or None) if nullable else (lambda raw: raw),
    )


def _mxc_field(key: str, section: str, field_name: str, label: str, description: str) -> BridgeSettingDefinition:
    """An optional mxc:// URI."""
    base = _str_field(key, section, field_name, label, description, nullable=True)

    def _parse(value: Any) -> str | None:
        parsed = base.parse(value)
        if parsed is not None and not parsed.startswith("mxc://"):
            raise SettingError(f'"{key}" must be an mxc:// URI, or empty.')
        return parsed

    return dataclasses.replace(base, parse=_parse)


def _enum_field(
    key: str, section: str, field_name: str, label: str, description: str, choices: tuple[str, ...],
    *, editable: bool = True, sensitive: bool = False,
) -> BridgeSettingDefinition:
    def _parse(value: Any) -> str:
        if not isinstance(value, str) or value not in choices:
            raise SettingError(f'"{key}" must be one of: {", ".join(choices)}.')
        return value

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="enum", enum_choices=choices, editable=editable, sensitive=sensitive,
        parse=_parse, serialize=lambda v: v, deserialize=lambda raw: raw,
    )


def _list_str_field(
    key: str, section: str, field_name: str, label: str, description: str,
    *, editable: bool = True, sensitive: bool = False, container: type = list,
    check: Callable[[str], str | None] | None = None,
) -> BridgeSettingDefinition:
    """``check`` returns an error message for a bad item, or None."""

    def _parse(value: Any) -> Any:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise SettingError(f'"{key}" must be a list of text values.')
        items = [item.strip() for item in value if item.strip()]
        for item in items:
            problem = check(item) if check is not None else None
            if problem:
                raise SettingError(f'"{key}": {problem}')
        return container(dict.fromkeys(items))

    return BridgeSettingDefinition(
        key=key, section=section, field_name=field_name, label=label, description=description,
        value_type="list_str", enum_choices=None, editable=editable, sensitive=sensitive,
        parse=_parse,
        serialize=lambda v: json.dumps(list(v)),
        deserialize=lambda raw: container(json.loads(raw)),
    )


def _check_mxid(item: str) -> str | None:
    return None if _MXID_RE.fullmatch(item) else f"{item!r} is not a Matrix user ID like @bot:example.org."


def _check_regex(item: str) -> str | None:
    try:
        re.compile(item)
    except re.error as exc:
        return f"{item!r} is not a valid regular expression: {exc}."
    return None


def _check_url(item: str) -> str | None:
    return None if re.fullmatch(r"https?://\S+", item) else f"{item!r} is not an http(s) URL."


_JOIN_RULES = ("knock", "invite", "public")

# Ordered like bridge/config.py, grouped by section.
_REGISTRY: dict[str, BridgeSettingDefinition] = {
    definition.key: definition
    for definition in (
        # -- bridge: deployment, config.yaml only --
        _str_field("bridge.domain", "bridge", "domain", "Domain", "The domain local users' handles live under. Set once at deployment.", editable=False),
        _str_field("bridge.public_base_url", "bridge", "public_base_url", "Public base URL", "The bridge's own PDS address, which every local account's DID document points at. Set once at deployment.", editable=False),
        _str_field("bridge.listen_host", "bridge", "listen_host", "Listen host", "The local address the bridge's HTTP server binds to.", editable=False),
        _int_field("bridge.listen_port", "bridge", "listen_port", "Listen port", "The local port the bridge's HTTP server binds to.", editable=False),
        _str_field("bridge.admin_token", "bridge", "admin_token", "Operator API token", "Bearer token for the operator endpoints under /_bridge/admin.", editable=False, sensitive=True, nullable=True),
        _str_field("bridge.internal_base_url", "bridge", "internal_base_url", "Internal base URL", "Where the homeserver pushes AppService transactions, if not directly to the listen host and port.", editable=False, nullable=True),
        _list_str_field("bridge.admins", "bridge", "admins", "Admins", "Matrix users treated as bridge admins. Config.yaml only: editing the admin list through the feature it gates would be a way to grant yourself admin.", editable=False),
        _bool_field("bridge.allow_db_setting_overrides", "bridge", "allow_db_setting_overrides", "Allow database setting overrides", "Whether this page can change settings at all. Config.yaml only, and always read from the file.", editable=False),
        # -- bridge: rooms and spaces --
        _str_field("bridge.space_name", "bridge", "space_name", "Space name", "Name of the personal space the bridge keeps for each user. Applies to spaces made after the change.", allow_empty=False),
        _mxc_field("bridge.space_avatar_mxc", "bridge", "space_avatar_mxc", "Space avatar", "An mxc:// avatar for those spaces; empty uses the bot's. Applies to spaces made after the change."),
        _str_field("bridge.notifications_room_name", "bridge", "notifications_room_name", "Notifications room name", "Name of each user's notifications room. Applies to rooms made after the change.", allow_empty=False),
        _mxc_field("bridge.notifications_room_avatar_mxc", "bridge", "notifications_room_avatar_mxc", "Notifications room avatar", "An mxc:// avatar for notifications rooms; empty uses the bot's. Applies to rooms made after the change."),
        _bool_field("bridge.notifications_room_as_dm", "bridge", "notifications_room_as_dm", "Notifications room as DM", "Create each notifications room as a direct message with the bot rather than an ordinary room. Applies to rooms made after the change."),
        _float_field("bridge.video_conversion_max_mb", "bridge", "video_conversion_max_mb", "Video conversion limit (MB)", "The largest video converted to MP4 when Bluesky can't play its format; larger ones go out as a link. 0 turns conversion off.", minimum=0),
        # -- bridge: MSC4501 and friends --
        _bool_field("bridge.use_msc4501_post_event_type", "bridge", "use_msc4501_post_event_type", "MSC4501 post event type", "Mirror posts as org.matrix.msc4501.social.post events instead of m.room.message. Not recommended yet: a client that doesn't know the type shows nothing."),
        _bool_field("bridge.set_msc4501_relates_to", "bridge", "set_msc4501_relates_to", "Set MSC4501 relates_to", "Add org.matrix.msc4501.social.relates_to to mirrored replies, quotes and reposts. Purely additive."),
        _bool_field("bridge.use_msc4501_content_inline", "bridge", "use_msc4501_content_inline", "MSC4501 content_inline for reposts", "For a mirrored repost, assert that the event already is the reposted post instead of repeating its content inside the relation."),
        _enum_field("bridge.quote_import_policy", "bridge", "quote_import_policy", "Quote-post import policy", "Whether a quote-post's target gets imported when it isn't in Matrix yet: \"known\" (only if its author already has a room), \"always\" or \"never\".", ("known", "always", "never")),
        _float_field("bridge.repost_reaction_grace_seconds", "bridge", "repost_reaction_grace_seconds", "🔁 reaction grace (seconds)", "How long a 🔁 reaction waits before reposting, so the repost or quote record an MSC4501 client posts with it goes out alone. 0 to 10; 0 reposts at once.", minimum=0, maximum=10),
        _bool_field("bridge.msc4144_per_message_profiles", "bridge", "msc4144_per_message_profiles", "MSC4144 per-message profiles", "Give a message the bot sends on a user's behalf that user's name and avatar, so it reads as their own action."),
        _bool_field("bridge.chat_rooms_as_dms", "bridge", "chat_rooms_as_dms", "Chat rooms as DMs", "Create chat rooms as Matrix direct messages. Only turn on where DMs aren't encrypted by default: the bridge can't read an encrypted room."),
        _bool_field("bridge.set_msc4501_profile_room", "bridge", "set_msc4501_profile_room", "Set MSC4501 profile room", "Set org.matrix.msc4501.social.profile_room on every ghost's profile. Needs MSC4133 on the homeserver; existing ghosts are updated right away."),
        _bool_field("bridge.msc4607_profile_connections", "bridge", "msc4607_profile_connections", "MSC4607 profile connections", "Set each ghost's MSC4462/MSC4607 profile connections (its Bluesky handle and link) and vouch for them in its room. Needs MSC4133 on the homeserver. New ghosts and handle changes only: existing ghosts get it from ]refresh."),
        _bool_field("bridge.use_msc4069_inhibit_propagation", "bridge", "use_msc4069_inhibit_propagation", "MSC4069 profile updates", "When a ghost's name and avatar change together, send one member event per room instead of two. Needs MSC4069 on the homeserver (experimental in Synapse)."),
        _bool_field("bridge.use_msc4589_formatted_displayname", "bridge", "use_msc4589_formatted_displayname", "MSC4589 formatted display names", "Show an author's formatted display name (draft MSC4589), custom emoji as images, in the header line of reposts, quotes and replies. Clients that drop inline images, such as Element X, then show the name without its emoji."),
        _enum_field("bridge.ghost_room_join_rule", "bridge", "ghost_room_join_rule", "Remote User Room join rule", "Join rule of a Remote User Room. Existing rooms are updated right away.", _JOIN_RULES),
        _enum_field("bridge.local_profile_room_join_rule", "bridge", "local_profile_room_join_rule", "Profile Room join rule", "Join rule of a local user's own Profile Room. Existing rooms are updated right away.", _JOIN_RULES),
        _int_field("bridge.profile_room_invite_level", "bridge", "profile_room_invite_level", "Profile Room invite level", "The power level needed to invite people into a local user's Profile Room. Applied to new rooms, and to existing ones the bridge made the next time someone joins or leaves. 10 is Haven's \"Trusted\" level.", minimum=0, maximum=100),
        _int_field("bridge.ghost_room_invite_level", "bridge", "ghost_room_invite_level", "Remote User Room invite level", "The power level needed to invite people into a Remote User Room (not chat rooms). Applied to new rooms, and to existing ones the bridge made the next time someone joins or leaves.", minimum=0, maximum=100),
        _bool_field("bridge.world_readable_remote_rooms", "bridge", "world_readable_remote_rooms", "World-readable remote rooms", "Let Remote User Rooms be previewed without joining. Existing rooms are updated right away."),
        _bool_field("bridge.accept_federated_knocks", "bridge", "accept_federated_knocks", "Accept federated knocks", "Let in knocks from users on other homeservers too, not just this one."),
        _bool_field("bridge.backstage_space_enabled", "bridge", "backstage_space_enabled", "Backstage space", "Keep one hidden space every ghost joins once, so ghosts can join bridge rooms without an invite each time."),
        _int_field("bridge.widget_requests_per_minute", "bridge", "widget_requests_per_minute", "Widget requests per minute", "How many feed pages, searches and threads one user's widget may ask for each minute. 0: no limit.", minimum=0),
        _bool_field("bridge.widget_other_homeservers", "bridge", "widget_other_homeservers", "Widget for other homeservers", "Let users of other homeservers sign in to the widget. Without a grant they can only browse, loading everything from its source rather than through this server."),
        _bool_field("bridge.third_party_access", "bridge", "third_party_access", "Third-party access", "Let users of other homeservers that a bridge admin has granted access (]allow) have identities and use the bridge, or with a matrix-only grant only join its rooms. Off: nobody of another homeserver may, whatever the grants."),
        _bool_field("bridge.post_counts", "bridge", "post_counts", "External post counts", "Keep the like, repost, reply and quote counts mirrored posts have on Bluesky, fetched when a post is imported and when someone here interacts with it. Off: nothing is fetched or stored."),
        _int_field("bridge.post_counts_refresh_seconds", "bridge", "post_counts_refresh_seconds", "Post counts refresh interval (seconds)", "The least time between two refreshes of one post's counts.", minimum=0),
        _bool_field("bridge.posts_from_other_apps", "bridge", "posts_from_other_apps", "Posts from other apps", "Publish a post its owner made in another network's app, shown in their Profile Room by another bridge's bot with the software.haven.posted_elsewhere marker, here too, as if posted from Matrix."),
        _int_field("bridge.max_identities_per_user", "bridge", "max_identities_per_user", "Max identities per user", "How many Bluesky identities one Matrix user may have. Bridge admins are never held to it.", minimum=1),
        _int_field("bridge.profile_sync_interval_minutes", "bridge", "profile_sync_interval_minutes", "Profile sync interval (minutes)", "How often Profile Rooms with profile sync on are checked against their owner's global Matrix profile, which also catches banner changes. 0 turns the check off.", minimum=0),
        _list_str_field("bridge.additional_domains", "bridge", "additional_domains", "Additional domains", "More domains this bridge serves at their own addresses, each for one homeserver's users. Their users' handles are on that domain; its own address is the PDS of their identities and serves the widget.", editable=False, container=tuple),
        _bool_field("bridge.encryption.enabled", "bridge", "encryption.enabled", "Bot encryption", "Whether the bot can read and answer commands in encrypted rooms and post into encrypted rooms it serves. Needs homeserver setup, see INSTALL.md.", editable=False),
        _str_field("bridge.encryption.pickle_key", "bridge", "encryption.pickle_key", "Encryption pickle key", "Encrypts the bot's keys in the database. Never change it once set.", editable=False, sensitive=True, nullable=True),
        _str_field("bridge.encryption.device_display_name", "bridge", "encryption.device_display_name", "Bot device name", "Name of the bot's encryption device, as other users see it.", editable=False, nullable=True),
        # -- synapse: config.yaml only --
        _str_field("synapse.base_url", "synapse", "base_url", "Homeserver URL", "The homeserver's Client-Server API URL as the bridge reaches it. Set once at deployment.", editable=False),
        _str_field("synapse.server_name", "synapse", "server_name", "Server name", "The homeserver's server_name. Set once at deployment.", editable=False),
        _str_field("synapse.admin_token", "synapse", "admin_token", "Synapse admin token", "Optional Synapse admin token, only used to ask whether a user is a server admin.", editable=False, sensitive=True, nullable=True),
        # -- appservice --
        _str_field("appservice.registration_path", "appservice", "registration_path", "Registration file", "Path to the AppService registration file. Set once at deployment.", editable=False),
        _str_field("appservice.id", "appservice", "id", "AppService id", "The AppService's registered id. Set once at deployment.", editable=False),
        _str_field("appservice.hs_token", "appservice", "hs_token", "Homeserver token", "The registration's hs_token.", editable=False, sensitive=True),
        _str_field("appservice.as_token", "appservice", "as_token", "AppService token", "The registration's as_token.", editable=False, sensitive=True),
        _str_field("appservice.user_prefix", "appservice", "user_prefix", "Ghost user prefix", "Localpart prefix of every ghost. Set once at deployment.", editable=False),
        _str_field("appservice.bot_localpart", "appservice", "bot_localpart", "Bot localpart", "The bot's own localpart. Set once at deployment.", editable=False),
        _str_field("appservice.bot_display_name", "appservice", "bot_display_name", "Bot display name", "Display name of the bot's Matrix profile, applied right away. Empty leaves the current name alone.", nullable=True),
        _mxc_field("appservice.bot_avatar_mxc", "appservice", "bot_avatar_mxc", "Bot avatar", "An mxc:// avatar for the bot's Matrix profile, applied right away. Empty leaves the current avatar alone."),
        _str_field("appservice.command_prefix", "appservice", "command_prefix", "Command prefix", "What a command starts with when the bot isn't tagged. Must differ from every other bot sharing rooms with this one.", allow_empty=False),
        _list_str_field("appservice.other_command_prefixes", "appservice", "other_command_prefixes", "Other command prefixes", "Command prefixes of other bots and bridges sharing rooms with this one; such commands are never published.", container=tuple),
        _list_str_field("appservice.other_bot_users", "appservice", "other_bot_users", "Other bot users", "Other bots' exact MXIDs: a message tagging one is never published, and their messages are never acted on.", container=tuple, check=_check_mxid),
        _list_str_field("appservice.other_bridge_users", "appservice", "other_bridge_users", "Other bridge users", "Regular expressions matching other bridges' puppets; their messages and reactions are never acted on.", container=tuple, check=_check_regex),
        # -- storage: config.yaml only --
        _str_field("storage.backend", "storage", "backend", "Storage backend", "\"sqlite\" or \"postgresql\". Switching needs a data migration.", editable=False),
        _str_field("storage.data_dir", "storage", "data_dir", "Data directory", "Where the sqlite database and other files live.", editable=False),
        _str_field("storage.postgres.dsn", "storage", "postgres.dsn", "Postgres DSN", "Full Postgres connection string, if used instead of the fields below.", editable=False, sensitive=True, nullable=True),
        _str_field("storage.postgres.host", "storage", "postgres.host", "Postgres host", "Postgres connection host.", editable=False),
        _int_field("storage.postgres.port", "storage", "postgres.port", "Postgres port", "Postgres connection port.", editable=False),
        _str_field("storage.postgres.database", "storage", "postgres.database", "Postgres database", "Postgres database name.", editable=False),
        _str_field("storage.postgres.user", "storage", "postgres.user", "Postgres user", "Postgres connection user.", editable=False),
        _str_field("storage.postgres.password", "storage", "postgres.password", "Postgres password", "Postgres connection password.", editable=False, sensitive=True, nullable=True),
        # -- handles --
        _list_str_field("handles.reserved", "handles", "reserved", "Reserved handles", "Subdomains of the domain nobody may take as a handle, on top of the built-in list. Exact labels or globs like \"ns*\"."),
        _list_str_field("handles.allowed", "handles", "allowed", "Allowed handles", "Labels from the built-in reserved list this site hands out anyway."),
        _bool_field("handles.verify_routing", "handles", "verify_routing", "Verify handle routing", "Before granting a handle, check that its hostname really reaches this bridge. Only turn off for local development."),
        _enum_field("handles.domain_handles", "handles", "domain_handles", "Domain handles", "Who may take a domain itself as a handle (example.org rather than alice.example.org): \"admins\" (bridge admins) or \"off\" (nobody).", ("admins", "off")),
        # -- atproto --
        _str_field("atproto.plc_directory", "atproto", "plc_directory", "PLC directory", "The did:plc directory new accounts are registered with. Set once at deployment.", editable=False),
        _list_str_field("atproto.relays", "atproto", "relays", "Relays", "Relays asked to crawl this PDS, which is what makes local accounts visible in the Bluesky app.", check=_check_url),
        _list_str_field("atproto.jetstream_urls", "atproto", "jetstream_urls", "Jetstream endpoints", "Where followed accounts' new posts are received from. Connected to at startup, so config.yaml only.", editable=False),
        _int_field("atproto.follow_backfill_count", "atproto", "follow_backfill_count", "Follow backfill count", "How many recent posts of an account are mirrored when someone here first follows it, and what backfill pulls by default.", minimum=1),
        _int_field("atproto.catchup_minutes", "atproto", "catchup_minutes", "Catch-up interval (minutes)", "How often each followed account is asked directly for anything the live feed missed. 0 turns the check off.", minimum=0),
        _int_field("atproto.max_media_mb", "atproto", "max_media_mb", "Max media size (MB)", "Largest remote image or video mirrored into Matrix; anything bigger is linked instead.", minimum=1),
        _str_field("atproto.appview_url", "atproto", "appview_url", "AppView URL", "The AppView asked for notifications, the Following feed and post search on each account's behalf.", editable=False),
        _str_field("atproto.appview_did", "atproto", "appview_did", "AppView DID", "The AppView's service identity, which those requests are addressed to.", editable=False),
        _int_field("atproto.notification_poll_seconds", "atproto", "notification_poll_seconds", "Notification check interval (seconds)", "How often each account's notifications are checked. 0 turns notifications off.", minimum=0),
        _str_field("atproto.chat_url", "atproto", "chat_url", "Chat service URL", "The Bluesky chat service the bridge talks to on each account's behalf.", editable=False),
        _str_field("atproto.chat_did", "atproto", "chat_did", "Chat service DID", "The chat service's identity.", editable=False),
        _int_field("atproto.chat_poll_seconds", "atproto", "chat_poll_seconds", "Chat check interval (seconds)", "How often each account's chats are checked. 0 turns chat off.", minimum=0),
        _enum_field("atproto.chat_allow_incoming", "atproto", "chat_allow_incoming", "Who may start a chat", "Who may start a chat with a local account: \"all\", \"following\" or \"none\". Republished for every account right away.", ("all", "following", "none")),
        # -- logging --
        _enum_field("logging.level", "logging", "level", "Log level", "The bridge's log verbosity. Applied at startup, so config.yaml only.", ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"), editable=False),
        # -- encrypted_media --
        _list_str_field("encrypted_media.bridges", "encrypted_media", "bridges", "Sharing bridges", "Bot MXIDs of the bridges here that share decrypted copies of encrypted attachments, in the order they ask. Include this bridge.", container=tuple, check=_check_mxid),
        _float_field("encrypted_media.wait_seconds", "encrypted_media", "wait_seconds", "Sharing wait (seconds)", "How long each bridge waits, per place in that order, for the ones before it to ask first.", minimum=0),
    )
}


def known_settings() -> list[BridgeSettingDefinition]:
    """Every registered setting, in registry order."""
    return list(_REGISTRY.values())


def definition_for(key: str) -> BridgeSettingDefinition | None:
    return _REGISTRY.get(key)


def value_of(config: BridgeConfig, definition: BridgeSettingDefinition) -> Any:
    """``definition``'s value in ``config``. Never call this for a sensitive
    definition when building a response; callers check that."""
    value = _get_value(config, definition)
    if isinstance(value, tuple) and value and isinstance(value[0], AdditionalDomain):
        return [str(entry) for entry in value]  # shown as text, never edited
    return value


def validate_config(config: BridgeConfig) -> None:
    """The checks across fields that ``bridge.config.load_config`` makes.
    Raises ``SettingError``."""
    if config.appservice.command_prefix in config.appservice.other_command_prefixes:
        raise SettingError("appservice.other_command_prefixes must not include this bridge's own command_prefix.")


def build_effective_config(base_config: BridgeConfig, overrides: dict[str, str]) -> BridgeConfig:
    """``base_config`` with every stored override (by setting key) folded
    in. One for an unknown, non-editable or unreadable key, or one that
    would make the config invalid, is skipped with a warning."""
    config = base_config
    for key, raw in overrides.items():
        definition = _REGISTRY.get(key)
        if definition is None:
            logger.warning("Ignoring stored setting for unknown key %r.", key)
            continue
        if not definition.editable:
            logger.warning("Ignoring stored setting for config-file-only key %r.", key)
            continue
        try:
            candidate = _with_value(config, definition, definition.deserialize(raw))
            validate_config(candidate)
        except (ValueError, TypeError, SettingError):
            logger.warning("Ignoring unusable stored setting for %r: %r", key, raw)
            continue
        config = candidate
    return config


async def stored_overrides(repository: BridgeRepository) -> dict[str, str]:
    """Every stored override, by setting key."""
    rows = await repository.list_values(KEY_PREFIX)
    return {key[len(KEY_PREFIX):]: value for key, value in rows.items()}


async def effective_config(base_config: BridgeConfig, repository: BridgeRepository) -> BridgeConfig:
    """``base_config`` with the stored overrides folded in, unless
    ``bridge.allow_db_setting_overrides`` is off in that same file config,
    in which case it is returned as is without reading them."""
    if not base_config.bridge.allow_db_setting_overrides:
        return base_config
    return build_effective_config(base_config, await stored_overrides(repository))


async def apply_override(
    repository: BridgeRepository, key: str, raw_value: Any, *, current_config: BridgeConfig | None = None
) -> Any:
    """Validate and store one override; returns the stored native value.
    With ``current_config``, also refuses a value that would make it
    invalid as a whole. Callers check ``allow_db_setting_overrides`` first."""
    definition = _REGISTRY.get(key)
    if definition is None:
        raise SettingError(f'Unknown setting "{key}".')
    if not definition.editable:
        raise SettingError(f'"{key}" can only be changed in config.yaml.')
    value = definition.parse(raw_value)
    if current_config is not None:
        validate_config(_with_value(current_config, definition, value))
    await repository.set_value(KEY_PREFIX + key, definition.serialize(value))
    return value


async def clear_override(repository: BridgeRepository, key: str) -> None:
    """Remove one stored override, so ``key`` is what config.yaml says
    again. A no-op if there is none. Callers check
    ``allow_db_setting_overrides`` first."""
    definition = _REGISTRY.get(key)
    if definition is None:
        raise SettingError(f'Unknown setting "{key}".')
    if not definition.editable:
        raise SettingError(f'"{key}" can only be changed in config.yaml.')
    await repository.delete_value(KEY_PREFIX + key)


# -- applying a change without a restart ------------------------------------------

# Settings each existing room is brought into line with by
# remote_accounts.apply_room_settings, which otherwise runs only at startup.
_ROOM_SETTING_KEYS = frozenset({
    "bridge.ghost_room_join_rule",
    "bridge.local_profile_room_join_rule",
    "bridge.world_readable_remote_rooms",
    "bridge.set_msc4501_profile_room",
})
_HANDLE_KEYS = frozenset({"handles.reserved", "handles.allowed", "handles.verify_routing", "atproto.relays"})
_BOT_PROFILE_KEYS = frozenset({"appservice.bot_display_name", "appservice.bot_avatar_mxc"})
_CHAT_KEYS = frozenset({"atproto.chat_poll_seconds", "atproto.chat_allow_incoming"})


def changed_keys(previous: BridgeConfig, current: BridgeConfig) -> set[str]:
    """The non-secret settings whose value differs between the two."""
    return {
        definition.key
        for definition in _REGISTRY.values()
        if not definition.sensitive and value_of(previous, definition) != value_of(current, definition)
    }


async def reapply_settings(app: FastAPI, previous: BridgeConfig) -> None:
    """Re-apply what was captured from ``previous`` at startup to the
    current ``app.state.config``. Everything else reads the config afresh."""
    # Imported here: these modules import much of the bridge, and
    # bridge.server imports this module through bridge.widget.
    from bridge.backstage_space import join_domain_bots_to_backstage_space
    from bridge.chat import ensure_all_declarations
    from bridge.domains import refresh_grant_domains
    from bridge.follows import run_in_background
    from bridge.remote_accounts import apply_room_settings
    from bridge.server import build_handle_policy, build_handle_prober, sync_bot_profile

    config = app.state.config
    changed = changed_keys(previous, config)
    if changed & _HANDLE_KEYS:
        app.state.handle_policy = build_handle_policy(config)
        await refresh_grant_domains(app)
        app.state.handle_prober = build_handle_prober(app.state.service_client, config)
        app.state.pds.update_settings(
            handle_policy=app.state.handle_policy, handle_prober=app.state.handle_prober, relays=config.atproto.relays
        )
    if changed & _BOT_PROFILE_KEYS:
        await sync_bot_profile(app.state.synapse, config)
    if changed & _ROOM_SETTING_KEYS:
        run_in_background(app, _logged(apply_room_settings(app), "Applying changed room settings"))
    if changed & _CHAT_KEYS:
        run_in_background(app, _logged(ensure_all_declarations(app), "Republishing chat declarations"))
    if "bridge.backstage_space_enabled" in changed and config.bridge.backstage_space_enabled:
        run_in_background(
            app, _logged(join_domain_bots_to_backstage_space(app), "Adding the domain bots to the backstage space")
        )


async def _logged(coroutine, what: str) -> None:
    try:
        await coroutine
    except Exception:
        logger.exception("%s failed", what)


async def refresh_effective_config(app: FastAPI) -> BridgeConfig:
    """Rebuild ``app.state.config`` after a settings change and re-apply
    whatever was captured at startup. Returns the new config."""
    previous = app.state.config
    app.state.config = await effective_config(app.state.base_config, app.state.repository)
    await reapply_settings(app, previous)
    return app.state.config
