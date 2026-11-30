"""Per-user preferences (the ``set`` command), as matrix-appservice-activitypub's
``;set``: a small registry of known settings, each with a code default.

Settings belong to the Matrix user, whichever room they run ``set`` from.
Storage is sparse, in the repository's key/value store
(``user_setting:<mxid>:<key>``): a value is only stored while it differs
from the default.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_KEY = "user_setting:{user}:{key}"


class SettingError(Exception):
    """An unknown key, or a value that doesn't parse. Its message is shown
    to the user as is."""


@dataclass(frozen=True)
class Setting:
    key: str
    default: bool
    description: str
    label: str = ""  # its name in the widget


# The bot's notifications, one setting per kind: (key, widget label, what
# turning it off stops). notify_user takes the kind as ``kind=<key>``.
_NOTIFICATION_KINDS = (
    ("notify_follows", "New followers", "a new follower"),
    ("notify_likes", "Likes", "a like of one of your posts"),
    ("notify_reposts", "Reposts", "a repost of one of your posts"),
    ("notify_quotes", "Quotes", "a quote of one of your posts"),
    ("notify_replies", "Replies", "a reply to one of your posts"),
    ("notify_mentions", "Mentions", "a post that mentions you"),
)

SETTINGS: dict[str, Setting] = {
    setting.key: setting
    for setting in (
        Setting(
            "notification_mentions",
            True,
            "Tag you in the bot's notifications of someone's follow, like, repost, reply, mention or quote, so "
            "they show in your client's Notifications panel and highlight like a mention. Off, they're plain "
            "messages and the notifications room's own setting alone decides.",
            "Mention me in notifications",
        ),
        *(Setting(key, True, f"Whether the bot notifies you of {what}.", label) for key, label, what in _NOTIFICATION_KINDS),
        Setting(
            "auto_decrypt_media",
            False,
            "Send the encrypted files you forward (from an end-to-end encrypted room) without asking first: the "
            "decrypted copy is made in the background. Off, you're asked about each one.",
            "Send encrypted files without asking",
        ),
    )
}
NOTIFICATION_KEYS = ("notification_mentions",) + tuple(key for key, _, _ in _NOTIFICATION_KINDS)
# Those in the widget's Settings > General tab.
GENERAL_KEYS = ("auto_decrypt_media",)


def _parse(raw: str) -> bool:
    value = raw.strip().lower()
    if value in ("on", "true", "yes", "1"):
        return True
    if value in ("off", "false", "no", "0"):
        return False
    raise SettingError(f'"{raw}" isn\'t a valid value, use "on" or "off".')


def _format(value: bool) -> str:
    return "on" if value else "off"


def _definition(key: str, prefix: str) -> Setting:
    setting = SETTINGS.get(key)
    if setting is None:
        raise SettingError(f'Unknown setting "{key}". Run "{prefix}set list" to see what\'s available.')
    return setting


async def get_setting(repository: Any, matrix_user_id: str, key: str) -> bool:
    """The user's value for ``key``: their stored one, or the default."""
    setting = SETTINGS[key]
    raw = await repository.get_value(_KEY.format(user=matrix_user_id, key=key))
    return setting.default if raw is None else raw == "true"


async def set_setting(repository: Any, matrix_user_id: str, key: str, raw_value: str, prefix: str = "") -> str:
    """Parse and store ``raw_value`` (or "default" to clear it). Returns the
    confirmation line; raises ``SettingError``."""
    setting = _definition(key, prefix)
    storage_key = _KEY.format(user=matrix_user_id, key=key)
    if raw_value.strip().lower() == "default":
        await repository.delete_value(storage_key)
        return f"{key} reset to its default ({_format(setting.default)})."
    value = _parse(raw_value)
    if value == setting.default:
        await repository.delete_value(storage_key)
    else:
        await repository.set_value(storage_key, "true" if value else "false")
    return f"{key} is now {_format(value)}."


async def describe(repository: Any, matrix_user_id: str, argument: str, prefix: str) -> str:
    """What ``set`` answers: every setting (no argument or "list"), one
    setting (a key), or the result of changing one (a key and a value)."""
    parts = argument.split(maxsplit=1)
    key = parts[0].lower() if parts else ""
    if not key or key == "list":
        lines = ["Your settings:"]
        for setting in SETTINGS.values():
            lines.append(f"- {setting.key}: {_format(await get_setting(repository, matrix_user_id, setting.key))}")
        lines.append(f'Change one with "{prefix}set <key> <value>".')
        return "\n".join(lines)
    setting = _definition(key, prefix)
    if len(parts) == 1:
        current = await get_setting(repository, matrix_user_id, key)
        return f"{key}: {_format(current)} (default: {_format(setting.default)}). {setting.description}"
    return await set_setting(repository, matrix_user_id, key, parts[1], prefix)
