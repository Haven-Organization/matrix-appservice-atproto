"""MSC4462/MSC4607 profile connections on ghosts, and the bot's
software.haven.verified_connections state that vouches for them. They
replace MSC4503's external handle, which is no longer written or cleared.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

from bridge.bridge_settings import build_effective_config, known_settings
from bridge.config import load_config
from bridge.msc4501 import CONNECTIONS_FIELD, EXTERNAL_HANDLE_FIELD, VERIFIED_CONNECTIONS_EVENT, profile_connections
from bridge.remote_accounts import apply_profile_connections, sync_remote_settings
from bridge.repository import RemoteAccount
from bridge.synapse_client import SynapseError

BASE_YAML = """
bridge:
  domain: example.org
  public_base_url: https://pds.example.org
synapse:
  base_url: http://127.0.0.1:8008
  server_name: example.org
appservice:
  registration_path: ./registration.yaml
  id: atproto
  hs_token: hs-secret
  as_token: as-secret
  bot_avatar_mxc: mxc://example.org/bsky
"""

GHOST = "@bsky_did_plc_abc:example.org"
ROOM = "!room:example.org"


def make_config(tmp_path, extra: str = ""):
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML + extra)
    return load_config(path)


class FakeSynapse:
    def __init__(self, profile=None, state=None):
        self.profile = dict(profile or {})
        self.state = dict(state or {})
        self.set_fields: list[tuple] = []
        self.deleted: list[tuple] = []
        self.sent: list[tuple] = []

    async def get_profile(self, user_id):
        return dict(self.profile)

    async def set_profile_field(self, user_id, key, value):
        self.set_fields.append((user_id, key, value))
        self.profile[key] = value

    async def delete_profile_field(self, user_id, key):
        self.deleted.append((user_id, key))
        self.profile.pop(key, None)

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        return self.state.get((room_id, event_type, state_key))

    async def send_state_event(self, room_id, event_type, content, *, as_user_id, state_key=""):
        if state_key.startswith("@") and state_key != as_user_id:
            # The spec's auth rule: a key starting with "@" is that user's own.
            raise SynapseError(403, "M_FORBIDDEN", "You are not allowed to set others state")
        self.sent.append((room_id, event_type, state_key, content, as_user_id))
        self.state[(room_id, event_type, state_key)] = content


def make_app(config, synapse):
    return SimpleNamespace(state=SimpleNamespace(config=config, synapse=synapse))


def test_setting_parses_and_the_old_one_is_gone(tmp_path) -> None:
    assert make_config(tmp_path).bridge.msc4607_profile_connections is False
    yaml = BASE_YAML.replace("bridge:\n", "bridge:\n  msc4607_profile_connections: true\n  msc4503_external_handle: both\n")
    path = tmp_path / "config.yaml"
    path.write_text(yaml)
    config = load_config(path)
    assert config.bridge.msc4607_profile_connections is True
    assert not hasattr(config.bridge, "msc4503_external_handle")
    keys = {d.key for d in known_settings()}
    assert "bridge.msc4607_profile_connections" in keys and "bridge.msc4503_external_handle" not in keys
    # A value stored before the setting was removed is skipped, not an error.
    assert build_effective_config(config, {"bridge.msc4503_external_handle": "both"}) == config


def test_connections_shape(tmp_path) -> None:
    config = make_config(tmp_path)
    assert profile_connections(config, handle="alice.example.org", did="did:plc:abc") == [{
        "description": "Bluesky",
        "uri": "https://bsky.app/profile/alice.example.org",
        "org.matrix.msc4607.platform": "atproto",
        "org.matrix.msc4607.icon": "mxc://example.org/bsky",
        "org.matrix.msc4607.value": "@alice.example.org",
    }]
    (invalid,) = profile_connections(config, handle="handle.invalid", did="did:plc:abc")
    assert invalid["uri"] == "https://bsky.app/profile/did:plc:abc"
    assert invalid["org.matrix.msc4607.value"] == "did:plc:abc"
    no_icon = dataclasses.replace(config, appservice=dataclasses.replace(config.appservice, bot_avatar_mxc=None))
    (plain,) = profile_connections(no_icon, handle="a" * 300, did="did:plc:abc")
    assert "org.matrix.msc4607.icon" not in plain and len(plain["org.matrix.msc4607.value"]) == 200
    assert not any(k.startswith("org.matrix.msc4607.formatted") or k == "displayname" for k in plain)


def _on(config):
    return dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, msc4607_profile_connections=True))


def test_off_sets_and_clears_nothing(tmp_path) -> None:
    synapse = FakeSynapse(profile={EXTERNAL_HANDLE_FIELD: {"handle": "@old"}, CONNECTIONS_FIELD: ["kept"]})
    app = make_app(make_config(tmp_path), synapse)
    asyncio.run(apply_profile_connections(app, GHOST, ROOM, handle="alice.example.org", did="did:plc:abc"))
    assert synapse.set_fields == [] and synapse.deleted == [] and synapse.sent == []


def test_on_sets_field_and_bot_state_then_skips_when_equal(tmp_path) -> None:
    config = _on(make_config(tmp_path))
    synapse = FakeSynapse()
    app = make_app(config, synapse)
    run = lambda: asyncio.run(  # noqa: E731
        apply_profile_connections(app, GHOST, ROOM, handle="alice.example.org", did="did:plc:abc")
    )
    run()
    connections = profile_connections(config, handle="alice.example.org", did="did:plc:abc")
    assert synapse.set_fields == [(GHOST, CONNECTIONS_FIELD, connections)]
    bot = f"@{config.appservice.bot_localpart}:example.org"
    assert synapse.sent == [(ROOM, VERIFIED_CONNECTIONS_EVENT, "atproto", {"user_id": GHOST, "connections": connections}, bot)]
    run()
    assert len(synapse.set_fields) == 1 and len(synapse.sent) == 1


def test_no_room_sets_only_the_profile_field(tmp_path) -> None:
    synapse = FakeSynapse()
    app = make_app(_on(make_config(tmp_path)), synapse)
    asyncio.run(apply_profile_connections(app, GHOST, None, handle="alice.example.org", did="did:plc:abc"))
    assert len(synapse.set_fields) == 1 and synapse.sent == []


def test_settings_resync_leaves_msc4503_alone_and_adds_no_connections(tmp_path) -> None:
    """The startup and settings re-sync never fills connections in on
    existing ghosts: an admin cuts those over with ]refresh."""
    config = _on(make_config(tmp_path))
    old = {"handle": "@alice.example.org", "protocol": {"id": "atproto"}}
    synapse = FakeSynapse(profile={EXTERNAL_HANDLE_FIELD: old})
    app = make_app(config, synapse)
    remote = RemoteAccount("did:plc:abc", "alice.example.org", "https://pds.example.org", GHOST, ROOM)
    asyncio.run(sync_remote_settings(app, remote))
    assert all(key != EXTERNAL_HANDLE_FIELD for _, key in synapse.deleted)
    assert all(key != EXTERNAL_HANDLE_FIELD for _, key, _ in synapse.set_fields)
    assert synapse.profile[EXTERNAL_HANDLE_FIELD] == old
    assert CONNECTIONS_FIELD not in synapse.profile
    assert not any(event == VERIFIED_CONNECTIONS_EVENT for _, event, _, _, _ in synapse.sent)
    assert "bridge.msc4607_profile_connections" not in remote_accounts_room_keys()


def remote_accounts_room_keys():
    from bridge.bridge_settings import _ROOM_SETTING_KEYS

    return _ROOM_SETTING_KEYS


class _Repo:
    def __init__(self):
        self.saved = []

    async def save_remote_account(self, remote):
        self.saved.append(remote)


def _refresh(tmp_path, monkeypatch, *, old_handle, new_handle):
    from bridge import remote_accounts

    async def profile(*args, **kwargs):
        return "Alice", "", None, {}

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(remote_accounts, "_apply_profile", profile)
    monkeypatch.setattr(remote_accounts, "_apply_banner", nothing)
    monkeypatch.setattr(remote_accounts, "apply_pinned_post", nothing)
    monkeypatch.setattr(remote_accounts, "send_bridge_info", nothing)
    config = _on(make_config(tmp_path))
    synapse = FakeSynapse()
    app = make_app(config, synapse)
    app.state.repository = _Repo()
    app.state.http_client = None
    remote = RemoteAccount("did:plc:abc", old_handle, "https://pds.example.org", GHOST, ROOM)
    identity = SimpleNamespace(did="did:plc:abc", handle=new_handle, pds="https://pds.example.org")
    asyncio.run(remote_accounts.refresh_remote_account(app, remote, identity))
    return synapse


def test_a_profile_refresh_with_the_same_handle_leaves_connections_alone(tmp_path, monkeypatch) -> None:
    synapse = _refresh(tmp_path, monkeypatch, old_handle="alice.example.org", new_handle="alice.example.org")
    assert CONNECTIONS_FIELD not in synapse.profile
    assert not synapse.sent


def test_a_handle_change_updates_connections_and_the_bot_state(tmp_path, monkeypatch) -> None:
    synapse = _refresh(tmp_path, monkeypatch, old_handle="alice.example.org", new_handle="alice.example.com")
    assert synapse.profile[CONNECTIONS_FIELD][0]["org.matrix.msc4607.value"] == "@alice.example.com"
    assert [(room, event, key) for room, event, key, _, _ in synapse.sent] == [(ROOM, VERIFIED_CONNECTIONS_EVENT, "atproto")]
