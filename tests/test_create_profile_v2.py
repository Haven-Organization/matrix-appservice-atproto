"""The widget's combined Create Profile (bridge.new_profile): a new or
adopted Profile Room in one call, the dry run before it, and the
``]sync profile`` command.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import bridge.new_profile as new_profile
import bridge.profile_rooms as profile_rooms
import bridge.widget as widget
from bridge import global_profile_sync as sync
from bridge.atproto.handles import HandlePolicy
from bridge.config import load_config
from bridge.domains import HandleDomains
from bridge.msc4501 import PROFILE_BANNER_STATE_TYPE, SOCIAL_PROFILE_USER_ID_STATE_TYPE
from bridge.repository import Account
from bridge.sqlite_repository import SqliteBridgeRepository
from tests.test_bridge_settings import BASE_YAML
from tests.test_profile_sync import BOT, OTHER, OWNER, FakeSynapse, shared_room

ROOM = "!mine:example.org"
GLOBAL = {
    "displayname": "Alice Global", "avatar_url": "mxc://example.org/global-avatar",
    sync.GLOBAL_BANNER_FIELD: "mxc://example.org/global-banner",
}


class FakePds:
    def __init__(self, repository, policy) -> None:
        self.repository = repository
        self.policy = policy
        self.created: list[str] = []

    def handle_of(self, account):
        return self.policy.handle_for_label(account.label)

    async def create_account(self, user, *, label=None):
        existing = await self.repository.get_account_for_label(label)
        if existing is not None:
            return existing
        self.created.append(label)
        account = Account(
            did=f"did:plc:{label.replace('.', '').ljust(24, 'x')[:24]}", matrix_user_id=user, label=label,
            signing_key_hex="00" * 32, genesis_operation="{}", plc_registered=True, active=True, rev="",
            commit_cid="", commit_block=b"", data_cid="", created_at="2026-12-05",
        )
        await self.repository.create_account(account)
        return account


class Synapse(FakeSynapse):
    def __init__(self) -> None:
        super().__init__()
        self.notices: list[tuple[str, str]] = []
        self.media: dict[str, SimpleNamespace] = {}

    async def send_message_event(self, room_id, content, *, as_user_id, **kwargs):
        self.notices.append((room_id, content["body"]))
        return "$notice"

    async def download_media(self, mxc):
        return self.media.get(mxc)


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML)
    config = load_config(path)
    repository = SqliteBridgeRepository(":memory:")
    synapse = Synapse()
    synapse.profiles[OWNER] = dict(GLOBAL)
    policy = HandleDomains(HandlePolicy("example.org", reserved=[], allowed=[], infrastructure=set()), server_name="example.org")

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(profile_rooms, "sync_profile_record", noop)
    monkeypatch.setattr(profile_rooms, "add_bridge_widget", noop)
    monkeypatch.setattr(new_profile, "ensure_user_rooms", noop)
    monkeypatch.setattr(new_profile, "ensure_declaration", noop)
    sleeps: list[float] = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(sync.asyncio, "sleep", no_sleep)

    app = FastAPI()
    app.include_router(widget.router)
    app.state.base_config = app.state.config = config
    app.state.repository = repository
    app.state.synapse = synapse
    app.state.handle_policy = policy
    app.state.handle_prober = None
    app.state.background_tasks = set()
    app.state.pds = FakePds(repository, policy)
    return SimpleNamespace(app=app, client=TestClient(app), synapse=synapse, repository=repository, pds=app.state.pds,
                           sleeps=sleeps)


def auth(user=OWNER):
    return {"Authorization": f"Bearer {widget._new_session(user)}"}


def create(env, **body):
    response = env.client.post("/widget/api/new_profile", json=body, headers=auth())
    assert response.status_code == 200, response.text
    return response.json()


def run(coroutine):
    return asyncio.run(coroutine)


def stored(env, room_id):
    return json.loads(run(env.repository.get_value(sync.KEY_PREFIX + room_id)))


def my_room(env, *, marked=OWNER, owner_level=100, bot_level=100, space=False, bot_joined=False):
    """A room of the owner's, marked as their profile room, the bot invited."""
    shared_room(env.synapse, ROOM, owner_level=owner_level, bot_level=bot_level)
    if not bot_joined:
        env.synapse.put(ROOM, "m.room.member", {"membership": "invite"}, state_key=BOT)
    if space:
        env.synapse.put(ROOM, "m.room.create", {"room_version": "11", "type": "m.space"})
    env.synapse.put(ROOM, SOCIAL_PROFILE_USER_ID_STATE_TYPE, {"user_id": marked})
    env.synapse.put(ROOM, "m.room.name", {"name": "Alice Global"})
    env.synapse.put(ROOM, "m.room.avatar", {"url": "mxc://example.org/old-avatar"})


def sent_types(env, room_id=ROOM):
    return [event_type for room, event_type, _content in env.synapse.sent if room == room_id]


# the context


def test_the_context_has_what_create_profile_needs(env):
    profile = env.client.get("/widget/api/context", headers=auth()).json()["profile"]
    assert profile["create_v2"] is True
    assert profile["link_bot"] == BOT
    assert profile["sibling_bots"] == []
    assert profile["matrix"] == {
        "display_name": "Alice Global", "avatar_mxc": "mxc://example.org/global-avatar",
        "banner_mxc": "mxc://example.org/global-banner",
    }
    outsider = env.client.get("/widget/api/context", headers=auth("@eve:elsewhere.example.com"))
    assert outsider.json()["profile"]["matrix"] is None


# dry run


def test_a_dry_run_checks_without_touching_anything(env):
    my_room(env)
    assert create(env, dry_run=True, custom_id="", room_id=ROOM, sync=True) == {"ok": True, "message": ""}
    assert create(env, dry_run=True, custom_id="work", room_id="", sync=False) == {"ok": True, "message": ""}
    assert env.pds.created == [] and env.synapse.joined == [] and env.synapse.created_rooms == []
    assert env.synapse.sent == []
    assert run(env.repository.list_accounts_for_user(OWNER)) == []


def test_a_dry_run_refuses_what_it_can_tell(env):
    answer = create(env, dry_run=True, custom_id="work.example.com", sync=False)
    assert answer["ok"] is False and "example.org" in answer["message"]
    env.synapse.put(ROOM, "m.room.member", {"membership": "ban"}, state_key=BOT)
    answer = create(env, dry_run=True, room_id=ROOM, sync=False)
    assert answer["ok"] is False and "banned" in answer["message"]
    assert env.pds.created == []


def test_malformed_requests_are_400(env):
    for body in ({"sync": "yes"}, {"room_id": "not a room"}, {"avatar_mxc": "https://example.org/a.png"},
                 {"display_name": "x" * 65}, {"custom_id": "two words"}):
        assert env.client.post("/widget/api/new_profile", json=body, headers=auth()).status_code == 400


# a new room


def test_a_new_room_with_sync_takes_the_global_profile_and_follows_it(env):
    answer = create(env, custom_id="", room_id="", sync=True, display_name="ignored", bio="Hello there")
    assert answer["ok"] is True and answer["handle"] == "alice.example.org"
    room_id = answer["room_id"]
    made = env.synapse.created_rooms[0]
    assert (made["name"], made["avatar_mxc"], made["topic"]) == (
        "Alice Global", "mxc://example.org/global-avatar", "Hello there",
    )
    assert made["power_level_users"] == {OWNER: 99}  # the bot is the creator, above them
    assert env.synapse.content(room_id, PROFILE_BANNER_STATE_TYPE) == {"url": "mxc://example.org/global-banner"}
    state = stored(env, room_id)
    assert state["on"] is True and state["user"] == OWNER
    assert (state["display_name"], state["avatar_mxc"], state["banner_mxc"]) == (
        "Alice Global", "mxc://example.org/global-avatar", "mxc://example.org/global-banner",
    )
    # Nothing changed globally since: nothing to send.
    env.synapse.sent.clear()
    assert run(sync.sync_room(env.app, room_id, delay=False)) is None
    assert env.synapse.sent == []


def test_a_new_room_without_sync_takes_what_was_chosen(env):
    answer = create(
        env, custom_id="work", sync=False, display_name="Work me", bio="Bio", avatar_mxc="mxc://example.org/chosen",
        banner_mxc=None,
    )
    assert answer["ok"] and answer["handle"] == "work.example.org"
    made = env.synapse.created_rooms[0]
    assert (made["name"], made["avatar_mxc"], made["topic"]) == ("Work me", "mxc://example.org/chosen", "Bio")
    assert PROFILE_BANNER_STATE_TYPE not in sent_types(env, answer["room_id"])
    assert stored(env, answer["room_id"])["on"] is False


def test_an_identity_that_has_a_room_already_is_refused(env):
    assert create(env, sync=False)["ok"]
    answer = create(env, sync=False)
    assert answer["ok"] is False and "already have" in answer["message"]
    assert len(env.synapse.created_rooms) == 1


# adopting a room


def test_adopting_a_room_with_sync_sends_only_what_differs(env):
    my_room(env)
    answer = create(env, room_id=ROOM, sync=True, bio="My bio")
    assert answer["ok"] is True and "needs_power" not in answer, answer
    assert env.synapse.joined == [ROOM]
    account = run(env.repository.get_account_for_profile_room(ROOM))
    assert account is not None and account.matrix_user_id == OWNER
    # The name already matched, and the room already named its owner.
    assert sorted(sent_types(env)) == sorted(["m.room.avatar", PROFILE_BANNER_STATE_TYPE, "m.room.topic"])
    assert env.synapse.content(ROOM, "m.room.avatar") == {"url": "mxc://example.org/global-avatar"}
    assert env.synapse.content(ROOM, "m.room.topic") == {"topic": "My bio"}
    state = stored(env, ROOM)
    assert state["on"] is True and state["banner_mxc"] == "mxc://example.org/global-banner"


def test_adopting_without_sync_leaves_what_was_not_chosen(env):
    my_room(env)
    answer = create(env, room_id=ROOM, sync=False, display_name="Chosen", bio=None)
    assert answer["ok"] is True
    assert sent_types(env) == ["m.room.name"]
    assert env.synapse.content(ROOM, "m.room.avatar") == {"url": "mxc://example.org/old-avatar"}


@pytest.mark.parametrize("room, words", [
    (dict(marked=OTHER), "isn't marked as your own"),
    (dict(space=True), "space"),
    (dict(owner_level=0), "power"),
])
def test_a_room_that_may_not_be_adopted_is_left_again(env, room, words):
    my_room(env, **room)
    answer = create(env, room_id=ROOM, sync=True)
    assert answer["ok"] is False and words in answer["message"]
    assert env.synapse.left == [ROOM]
    assert env.pds.created == [] and run(env.repository.list_accounts_for_user(OWNER)) == []
    assert env.synapse.sent == []


def test_a_room_already_used_by_the_bridge_is_not_left(env):
    my_room(env, bot_joined=True)
    run(env.repository.set_notifications_room(OWNER, ROOM))
    answer = create(env, room_id=ROOM, sync=True)
    assert answer["ok"] is False and env.synapse.left == []


def test_without_power_the_bot_still_links_and_says_what_it_needs(env):
    my_room(env, bot_level=0)
    answer = create(env, room_id=ROOM, sync=True, bio="Bio")
    assert answer["ok"] is True
    assert sorted(answer["needs_power"]) == sorted(["m.room.avatar", PROFILE_BANNER_STATE_TYPE, "m.room.topic"])
    assert run(env.repository.get_account_for_profile_room(ROOM)) is not None
    assert env.synapse.sent == [] and env.sleeps == []  # no sibling to wait for
    # The page raises the bot's level, then asks again.
    env.synapse.put(ROOM, "m.room.power_levels", {"users": {OWNER: 100, BOT: 50}, "state_default": 50})
    again = env.client.post("/widget/api/profile_sync_now", json={}, headers=auth()).json()
    assert again == {"ok": True, "message": "Your Profile Room is up to date."}
    assert env.synapse.content(ROOM, "m.room.topic") == {"topic": "Bio"}
    assert env.synapse.content(ROOM, "m.room.avatar") == {"url": "mxc://example.org/global-avatar"}
    assert "pending" not in stored(env, ROOM)


def test_what_the_owner_may_not_set_is_never_set_for_them(env):
    my_room(env)
    env.synapse.put(ROOM, "m.room.power_levels", {
        "users": {OWNER: 50, BOT: 100}, "state_default": 50, "events": {"m.room.avatar": 100},
    })
    answer = create(env, room_id=ROOM, sync=True)
    assert answer["ok"] is True
    assert "m.room.avatar" not in sent_types(env)
    assert env.synapse.content(ROOM, "m.room.avatar") == {"url": "mxc://example.org/old-avatar"}
    assert "avatar" in answer["message"]


# images


def test_upload_image(env):
    def upload(data, content_type):
        return env.client.post("/widget/api/upload_image", content=data,
                               headers={**auth(), "Content-Type": content_type})

    assert upload(b"GIF89a", "text/html").status_code == 415
    assert upload(b"", "image/png").status_code == 400
    assert upload(b"x" * (10 * 1024 * 1024 + 1), "image/png").status_code == 413
    answer = upload(b"\x89PNG", "image/png")
    assert answer.status_code == 200 and answer.json() == {"mxc": "mxc://example.org/uploaded"}
    outsider = env.client.post("/widget/api/upload_image", content=b"x",
                               headers={**auth("@eve:elsewhere.example.com"), "Content-Type": "image/png"})
    assert outsider.status_code == 403


def test_my_banner(env):
    assert env.client.get("/widget/api/my_banner", headers=auth()).status_code == 404
    env.synapse.media["mxc://example.org/global-banner"] = SimpleNamespace(content=b"img", content_type="image/png")
    answer = env.client.get("/widget/api/my_banner", headers=auth())
    assert answer.status_code == 200 and answer.content == b"img"


# ]sync profile


def test_the_sync_profile_command(env):
    my_room(env)
    assert create(env, room_id=ROOM, sync=False)["ok"]
    request = SimpleNamespace(app=env.app)

    def command(argument, sender=OWNER):
        env.synapse.notices.clear()
        run(new_profile.handle_sync_profile(request, sender=sender, room_id=ROOM, argument=argument))
        return env.synapse.notices[-1][1]

    assert "is off" in command("")
    assert "Only this Profile Room's owner" in command("on", sender=OTHER)
    assert "is on" in command("on")
    assert env.synapse.content(ROOM, "m.room.avatar") == {"url": "mxc://example.org/global-avatar"}
    assert stored(env, ROOM)["on"] is True
    assert "is on" in command("")
    assert "is off" in command("off")
    assert stored(env, ROOM)["on"] is False
    assert "Usage" in command("maybe")
    run(new_profile.handle_sync_profile(request, sender=OWNER, room_id="!else:example.org", argument="on"))
    assert "in a Profile Room" in env.synapse.notices[-1][1]
