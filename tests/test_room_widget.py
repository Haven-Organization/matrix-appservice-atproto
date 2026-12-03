"""The bridge adds its widget by itself only to a local user's own rooms:
the Profile Room and the notifications room.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from bridge.room_widget import add_missing_widgets

USER = "@carol:example.org"
PROFILE, NOTIFICATIONS, SPACE, CHAT, REMOTE = (f"!{n}:example.org" for n in ("profile", "notes", "space", "chat", "remote"))


class FakeRepository:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def list_accounts(self):
        return [SimpleNamespace(matrix_user_id=USER, did="did:plc:carol", profile_room_id=PROFILE)]

    async def list_remote_accounts(self):
        return [SimpleNamespace(room_id=REMOTE)]

    async def get_notifications_room(self, user):
        return NOTIFICATIONS

    async def get_user_space(self, user):
        return SPACE

    async def list_chat_rooms(self, did):
        return [SimpleNamespace(room_id=CHAT)]

    async def get_value(self, key):
        return self.values.get(key)

    async def set_value(self, key, value):
        self.values[key] = value


class FakeSynapse:
    def __init__(self) -> None:
        self.widget_rooms: list[str] = []

    async def send_state_event(self, room_id, event_type, content, *, state_key, as_user_id):
        if event_type == "m.widget":
            self.widget_rooms.append(room_id)


def test_only_the_users_own_rooms_get_the_widget() -> None:
    synapse = FakeSynapse()
    app = SimpleNamespace(state=SimpleNamespace(
        config=SimpleNamespace(
            appservice=SimpleNamespace(bot_localpart="bluesky", bot_avatar_mxc=None),
            synapse=SimpleNamespace(server_name="example.org"),
            bridge=SimpleNamespace(public_base_url="https://bridge.example.org"),
        ),
        synapse=synapse,
        repository=FakeRepository(),
    ))
    asyncio.run(add_missing_widgets(app))
    assert sorted(synapse.widget_rooms) == sorted([PROFILE, NOTIFICATIONS])


class SpaceSynapse:
    def __init__(self) -> None:
        self.state: dict[str, dict[tuple[str, str], dict]] = {}
        self.created: list[dict] = []

    async def create_room(self, **kwargs):
        room_id = f"!space{len(self.created) + 1}:example.org"
        self.created.append(kwargs)
        self.state[room_id] = {}
        return room_id

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        self.state.setdefault(room_id, {})[(event_type, state_key)] = content

    async def get_full_state(self, room_id, *, as_user_id):
        return [{"type": t, "state_key": k, "content": c} for (t, k), c in self.state.get(room_id, {}).items()]

    async def get_last_event_id(self, room_id, *, as_user_id):
        return "$last"


def test_replacing_a_space_moves_its_rooms() -> None:
    from bridge import spaces

    synapse = SpaceSynapse()
    repository = FakeRepository()
    space_of: dict[str, str] = {}

    async def get_user_space(user):
        return space_of.get(user)

    async def set_user_space(user, room_id):
        space_of[user] = room_id

    repository.get_user_space, repository.set_user_space = get_user_space, set_user_space
    app = SimpleNamespace(state=SimpleNamespace(
        config=SimpleNamespace(
            appservice=SimpleNamespace(bot_localpart="bluesky", bot_avatar_mxc=None),
            synapse=SimpleNamespace(server_name="example.org"),
            bridge=SimpleNamespace(space_name="Bluesky", space_avatar_mxc=None),
        ),
        synapse=synapse,
        repository=repository,
    ))

    async def scenario():
        old = await spaces.ensure_user_space(app, USER)
        await spaces.add_room_to_space(app, USER, NOTIFICATIONS, order=spaces.NOTIFICATIONS_ROOM_SPACE_ORDER)
        await spaces.add_room_to_space(app, USER, REMOTE)
        new = await spaces.replace_user_space(app, USER)
        return old, new

    old, new = asyncio.run(scenario())
    assert space_of[USER] == new != old
    children = {k: c for (t, k), c in synapse.state[new].items() if t == "m.space.child" and c.get("via")}
    assert set(children) == {NOTIFICATIONS, REMOTE} and children[NOTIFICATIONS]["order"] == "1"
    assert not any(t == "m.space.child" and c for (t, k), c in synapse.state[old].items())
    assert synapse.state[old][("m.room.tombstone", "")]["replacement_room"] == new
    assert synapse.created[-1]["predecessor"] == {"room_id": old, "event_id": "$last"}
