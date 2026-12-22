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


# Creating the room: a DM or an ordinary room, and the encrypted-DM fallback.


class CreatingSynapse:
    """Records room creation and what is done to the rooms made."""

    def __init__(self, encrypted: set[str] = frozenset()) -> None:
        self.encrypted = set(encrypted)
        self.created: list[dict] = []
        self.calls: list[tuple] = []
        self.sent: list[tuple[str, dict]] = []

    async def create_room(self, **kwargs):
        self.created.append(kwargs)
        return f"!room{len(self.created)}:example.org"

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        self.calls.append(("state", room_id, event_type))
        if event_type == "m.room.encryption" and room_id in self.encrypted:
            return {"algorithm": "m.megolm.v1.aes-sha2"}
        return None

    async def kick_user(self, room_id, user_id, *, as_user_id, reason=None):
        self.calls.append(("kick", room_id, user_id, as_user_id))

    async def leave_room(self, room_id, *, as_user_id):
        self.calls.append(("leave", room_id, as_user_id))

    async def forget_room(self, room_id, *, as_user_id):
        self.calls.append(("forget", room_id, as_user_id))

    async def send_message_event(self, room_id, content, *, as_user_id):
        self.sent.append((room_id, content))
        return "$e"


class RoomRepository(FakeRepository):
    def __init__(self) -> None:
        super().__init__()
        self.rooms: dict[str, str] = {}

    async def get_notifications_room(self, matrix_user_id):
        return self.rooms.get(matrix_user_id)

    async def set_notifications_room(self, matrix_user_id, room_id):
        self.rooms[matrix_user_id] = room_id


def _creating_app(monkeypatch, *, as_dm: bool = True, encrypted: set[str] = frozenset()) -> SimpleNamespace:
    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(notifications, "add_bridge_widget", nothing)
    monkeypatch.setattr(notifications, "add_room_to_space", nothing)
    config = SimpleNamespace(
        appservice=SimpleNamespace(bot_localpart="bluesky", bot_avatar_mxc=None),
        synapse=SimpleNamespace(server_name="example.org"),
        bridge=SimpleNamespace(
            notifications_room_name="AT Proto Notifications",
            notifications_room_avatar_mxc=None,
            notifications_room_as_dm=as_dm,
            additional_domains=(),
        ),
    )
    return SimpleNamespace(
        state=SimpleNamespace(config=config, synapse=CreatingSynapse(encrypted), repository=RoomRepository())
    )


def test_notifications_room_is_a_dm_by_default(monkeypatch) -> None:
    app = _creating_app(monkeypatch)
    assert asyncio.run(notifications.ensure_notifications_room(app, USER)) == "!room1:example.org"
    [created] = app.state.synapse.created
    assert created["is_direct"] is True
    assert created["preset"] == "trusted_private_chat"
    assert created["invite"] == [USER]
    assert not [c for c in app.state.synapse.calls if c[0] in ("leave", "forget")]


def test_notifications_room_can_be_an_ordinary_room(monkeypatch) -> None:
    app = _creating_app(monkeypatch, as_dm=False)
    assert asyncio.run(notifications.ensure_notifications_room(app, USER)) == "!room1:example.org"
    [created] = app.state.synapse.created
    assert created["is_direct"] is False
    assert created["preset"] == "private_chat"
    # Nothing to fall back from, so encryption isn't even checked.
    assert app.state.synapse.calls == []


def test_an_encrypted_dm_is_replaced_by_an_ordinary_room(monkeypatch, caplog) -> None:
    import logging

    caplog.set_level(logging.INFO, logger="bridge.notifications")
    app = _creating_app(monkeypatch, encrypted={"!room1:example.org"})
    assert notifications.can_encrypt(app.state.config) is False
    assert asyncio.run(notifications.ensure_notifications_room(app, USER)) == "!room2:example.org"
    synapse = app.state.synapse
    first, second = synapse.created
    assert first["is_direct"] is True and second["is_direct"] is False
    assert second["preset"] == "private_chat"
    bot = "@bluesky:example.org"
    assert [c for c in synapse.calls if c[0] != "state"] == [
        ("kick", "!room1:example.org", USER, bot),
        ("leave", "!room1:example.org", bot),
        ("forget", "!room1:example.org", bot),
    ]
    # The ordinary room is the one recorded and welcomed in.
    assert app.state.repository.rooms == {USER: "!room2:example.org"}
    assert [room for room, _ in synapse.sent] == ["!room2:example.org"]
    assert any("came out encrypted" in r.getMessage() and r.levelno == logging.INFO for r in caplog.records)


def test_the_fallback_keeps_a_predecessor(monkeypatch) -> None:
    app = _creating_app(monkeypatch, encrypted={"!room1:example.org"})
    predecessor = {"room_id": "!old:example.org", "event_id": "$last"}
    room_id = asyncio.run(
        notifications.create_notifications_room(app, USER, "@bluesky:example.org", predecessor=predecessor)
    )
    assert room_id == "!room2:example.org"
    assert [c["predecessor"] for c in app.state.synapse.created] == [predecessor, predecessor]


def test_an_unencrypted_dm_is_kept_even_if_the_bridge_could_encrypt(monkeypatch) -> None:
    monkeypatch.setattr(notifications, "can_encrypt", lambda config: True)
    app = _creating_app(monkeypatch, encrypted={"!room1:example.org"})
    assert asyncio.run(notifications.ensure_notifications_room(app, USER)) == "!room1:example.org"
    assert len(app.state.synapse.created) == 1


def test_welcome_wording_is_the_same_for_a_dm_and_a_room(monkeypatch) -> None:
    bodies = []
    for as_dm in (True, False):
        app = _creating_app(monkeypatch, as_dm=as_dm)
        asyncio.run(notifications.ensure_notifications_room(app, USER))
        [(_, content)] = app.state.synapse.sent
        bodies.append(content["body"])
        assert content["msgtype"] == "m.text"
        name, explanation = content["body"].split("\n")
        assert name == "AT Proto Notifications"
        assert explanation.startswith("I'll message you here whenever something happens on Bluesky that involves you: ")
        assert notifications.NOTIFIED_EVENTS in explanation
        assert "--" not in content["body"] and "\u2014" not in content["body"]
    assert bodies[0] == bodies[1]


def test_notifications_room_as_dm_config(tmp_path) -> None:
    import pytest

    from bridge.config import ConfigError, load_config

    base = (
        "bridge:\n  domain: example.org\n  public_base_url: https://pds.example.org\n{extra}"
        "synapse:\n  base_url: http://127.0.0.1:8008\n  server_name: example.org\n"
        "appservice:\n  registration_path: ./registration.yaml\n  id: atproto\n  hs_token: hs\n  as_token: as\n"
    )
    path = tmp_path / "config.yaml"
    path.write_text(base.format(extra=""))
    assert load_config(path).bridge.notifications_room_as_dm is True
    path.write_text(base.format(extra="  notifications_room_as_dm: false\n"))
    assert load_config(path).bridge.notifications_room_as_dm is False
    path.write_text(base.format(extra="  notifications_room_as_dm: sometimes\n"))
    with pytest.raises(ConfigError):
        load_config(path)


def test_notifications_room_as_dm_is_an_admin_setting() -> None:
    from bridge.bridge_settings import known_settings

    [definition] = [d for d in known_settings() if d.key == "bridge.notifications_room_as_dm"]
    assert definition.value_type == "bool" and definition.editable


def test_a_notifications_room_may_be_shared() -> None:
    # The same person's accounts on two homeservers, say, in one room.
    import asyncio

    from bridge.sqlite_repository import SqliteBridgeRepository

    async def run() -> None:
        repository = SqliteBridgeRepository(":memory:")
        await repository.set_notifications_room("@a:example.org", "!shared:example.org")
        await repository.set_notifications_room("@b:example.com", "!shared:example.org")
        await repository.set_notifications_room("@c:example.org", "!own:example.org")
        assert await repository.get_notifications_room_owners("!shared:example.org") == [
            "@a:example.org",
            "@b:example.com",
        ]
        assert await repository.get_notifications_room_owners("!own:example.org") == ["@c:example.org"]
        assert await repository.get_notifications_room_owners("!none:example.org") == []
        assert await repository.get_notifications_room("@b:example.com") == "!shared:example.org"

    asyncio.run(run())
