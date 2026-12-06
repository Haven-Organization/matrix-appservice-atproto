"""The room widget loads from the address of its room owner's domain, and
the startup pass moves a widget already in a room onto that address."""

from __future__ import annotations

from types import SimpleNamespace

import bridge.room_widget as room_widget
from bridge.domains import build_handle_domains
from bridge.synapse_client import SynapseError
from tests.test_identities import ALICE, make_config, run

CAROL = "@carol:example.com"


class FakeSynapse:
    def __init__(self) -> None:
        self.state: dict[tuple[str, str, str], dict] = {}

    async def send_state_event(self, room_id, event_type, content, *, state_key, as_user_id):
        self.state[(room_id, event_type, state_key)] = content

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        return self.state.get((room_id, event_type, state_key))


class FakeRepository:
    def __init__(self, accounts) -> None:
        self.accounts = accounts
        self.values: dict[str, str] = {}

    async def list_accounts(self):
        return self.accounts

    async def get_notifications_room(self, user):
        return None

    async def get_value(self, key):
        return self.values.get(key)

    async def set_value(self, key, value):
        self.values[key] = value


def _app(tmp_path, accounts=()):
    config = make_config(tmp_path)
    return SimpleNamespace(state=SimpleNamespace(
        config=config, handle_policy=build_handle_domains(config), synapse=FakeSynapse(),
        repository=FakeRepository(list(accounts)),
    ))


def _urls(app, room):
    return {t: c["url"] for (r, t, _k), c in app.state.synapse.state.items() if r == room}


def test_widget_loads_from_the_owners_domain(tmp_path):
    app = _app(tmp_path)
    assert run(room_widget.add_bridge_widget(app, "!c:example.com", CAROL))
    assert run(room_widget.add_bridge_widget(app, "!a:example.org", ALICE))
    assert run(room_widget.add_bridge_widget(app, "!x:example.org"))
    primary = app.state.config.bridge.public_base_url
    assert all(u.startswith("https://bridge.example.com/widget?") for u in _urls(app, "!c:example.com").values())
    assert all(u.startswith(primary + "/widget?") for u in _urls(app, "!a:example.org").values())
    assert all(u.startswith(primary + "/widget?") for u in _urls(app, "!x:example.org").values())
    assert len(_urls(app, "!c:example.com")) == 2  # m.widget and the legacy type


def test_startup_moves_a_widget_onto_its_owners_domain(tmp_path):
    rooms = [SimpleNamespace(profile_room_id="!c:example.com", matrix_user_id=CAROL),
             SimpleNamespace(profile_room_id="!a:example.org", matrix_user_id=ALICE)]
    app = _app(tmp_path, rooms)
    # Both added from the primary's address, as before this fix.
    run(room_widget.add_bridge_widget(app, "!c:example.com"))
    run(room_widget.add_bridge_widget(app, "!a:example.org"))
    before = _urls(app, "!a:example.org")
    run(room_widget.add_missing_widgets(app))
    moved = _urls(app, "!c:example.com")
    assert len(moved) == 2
    assert all(u.startswith("https://bridge.example.com/widget?matrix_user_id=$matrix_user_id") for u in moved.values())
    assert _urls(app, "!a:example.org") == before
    # A widget its room removed stays removed.
    widget_id = app.state.repository.values["widget_added:!c:example.com"]
    for state_type in room_widget.WIDGET_STATE_TYPES:
        app.state.synapse.state[("!c:example.com", state_type, widget_id)] = {}
    run(room_widget.add_missing_widgets(app))
    assert all(c == {} for (r, _t, _k), c in app.state.synapse.state.items() if r == "!c:example.com")


def test_unreadable_widget_state_is_skipped(tmp_path):
    rooms = [SimpleNamespace(profile_room_id="!c:example.com", matrix_user_id=CAROL)]
    app = _app(tmp_path, rooms)
    app.state.repository.values["widget_added:!c:example.com"] = "atproto-bridge-x"

    async def refuse(*args, **kwargs):
        raise SynapseError(403, "M_FORBIDDEN", "no")

    app.state.synapse.get_room_state = refuse
    run(room_widget.add_missing_widgets(app))
    assert app.state.synapse.state == {}
