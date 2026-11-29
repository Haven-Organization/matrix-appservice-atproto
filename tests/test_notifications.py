"""bridge.notifications.notify_user: notifications about someone's
interaction tag their recipient, so they reach clients' Notifications
panel, unless that user turned off their notification_mentions preference.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import bridge.notifications as notifications

USER = "@carol:example.org"
ROOM = "!notifications:example.org"


class FakeSynapse:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_message_event(self, room_id, content, *, as_user_id):
        assert room_id == ROOM
        self.sent.append(content)
        return f"$e{len(self.sent)}"


class FakeRepository:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get_value(self, key):
        return self.values.get(key)

    async def set_value(self, key, value):
        self.values[key] = value

    async def delete_value(self, key):
        self.values.pop(key, None)


def _app(monkeypatch) -> SimpleNamespace:
    async def room(app, matrix_user_id):
        return ROOM

    monkeypatch.setattr(notifications, "ensure_notifications_room", room)
    config = SimpleNamespace(
        appservice=SimpleNamespace(bot_localpart="bluesky"),
        synapse=SimpleNamespace(server_name="example.org"),
    )
    return SimpleNamespace(state=SimpleNamespace(config=config, synapse=FakeSynapse(), repository=FakeRepository()))


def test_interactions_tag_the_recipient(monkeypatch) -> None:
    app = _app(monkeypatch)
    asyncio.run(notifications.notify_user(app, USER, {"msgtype": "m.text", "body": "liked"}, kind="notify_likes"))
    asyncio.run(notifications.notify_user(app, USER, {"msgtype": "m.text", "body": "notice"}))
    tagged, plain = app.state.synapse.sent
    assert tagged["m.mentions"] == {"user_ids": [USER]}
    assert "m.mentions" not in plain


def test_nothing_is_tagged_once_the_user_turns_it_off(monkeypatch) -> None:
    from bridge.user_settings import describe

    app = _app(monkeypatch)
    repository = app.state.repository
    assert asyncio.run(describe(repository, USER, "notification_mentions off", "]")) == "notification_mentions is now off."
    asyncio.run(notifications.notify_user(app, USER, {"msgtype": "m.text", "body": "liked"}, kind="notify_likes"))
    assert "m.mentions" not in app.state.synapse.sent[0]
    # Someone else's preference is their own.
    asyncio.run(notifications.notify_user(app, "@dave:example.org", {"msgtype": "m.text", "body": "x"}, kind="notify_likes"))
    assert app.state.synapse.sent[1]["m.mentions"] == {"user_ids": ["@dave:example.org"]}


def test_a_kind_turned_off_is_not_sent(monkeypatch) -> None:
    from bridge.user_settings import describe

    app = _app(monkeypatch)
    asyncio.run(describe(app.state.repository, USER, "notify_likes off", "]"))
    assert asyncio.run(notifications.notify_user(app, USER, {"body": "liked"}, kind="notify_likes")) is None
    assert asyncio.run(notifications.notify_user(app, USER, {"body": "reposted"}, kind="notify_reposts")) is not None
    assert [c["body"] for c in app.state.synapse.sent] == ["reposted"]


def test_the_set_command() -> None:
    from bridge.user_settings import SettingError, describe

    repository = FakeRepository()
    listed = asyncio.run(describe(repository, USER, "", "]"))
    assert "- notification_mentions: on" in listed
    assert asyncio.run(describe(repository, USER, "notification_mentions", "]")).startswith(
        "notification_mentions: on (default: on)."
    )
    asyncio.run(describe(repository, USER, "notification_mentions off", "]"))
    assert repository.values == {f"user_setting:{USER}:notification_mentions": "false"}
    # Back to the default: nothing stored.
    assert asyncio.run(describe(repository, USER, "notification_mentions default", "]")).startswith("notification_mentions reset")
    asyncio.run(describe(repository, USER, "notification_mentions off", "]"))
    asyncio.run(describe(repository, USER, "notification_mentions on", "]"))
    assert repository.values == {}
    for bad in ("nonsense on", "notification_mentions maybe"):
        try:
            asyncio.run(describe(repository, USER, bad, "]"))
        except SettingError:
            pass
        else:
            raise AssertionError(bad)


def test_set_is_a_command() -> None:
    from bridge.commands import _extract_prefixed_command

    config = SimpleNamespace(appservice=SimpleNamespace(command_prefix="]"))
    content = {"msgtype": "m.text", "body": "]set notification_mentions off"}
    assert _extract_prefixed_command(content, config) == ("set", "notification_mentions off")
