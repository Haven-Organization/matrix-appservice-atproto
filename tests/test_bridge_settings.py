"""bridge.bridge_settings: settings changed from the widget, stored in
bridge_state over what config.yaml says.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest

from bridge import bridge_settings
from bridge.bridge_settings import (
    KEY_PREFIX,
    SettingError,
    apply_override,
    build_effective_config,
    clear_override,
    effective_config,
    known_settings,
    refresh_effective_config,
    value_of,
)
from bridge.config import load_config
from bridge.sqlite_repository import SqliteBridgeRepository

BASE_YAML = """
bridge:
  domain: example.org
  public_base_url: https://pds.example.org
  admin_token: operator-secret
synapse:
  base_url: http://127.0.0.1:8008
  server_name: example.org
appservice:
  registration_path: ./registration.yaml
  id: atproto
  hs_token: hs-secret
  as_token: as-secret
  other_command_prefixes: [";"]
"""


def make_config(tmp_path, extra: str = ""):
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML + extra)
    return load_config(path)


def run(coroutine):
    return asyncio.run(coroutine)


def test_every_config_field_is_registered(tmp_path):
    config = make_config(tmp_path)
    keys = {definition.key for definition in known_settings()}
    for section in ("bridge", "synapse", "appservice", "handles", "atproto", "logging", "encrypted_media"):
        for name, value in vars(getattr(config, section)).items():
            # A nested section (bridge.encryption) is registered field by field.
            names = [f"{name}.{sub}" for sub in vars(value)] if dataclasses.is_dataclass(value) else [name]
            for dotted in names:
                assert f"{section}.{dotted}" in keys, f"{section}.{dotted} is not registered"
    for definition in known_settings():
        value_of(config, definition)  # every registered path resolves


def test_secrets_and_startup_captures_are_not_editable():
    by_key = {definition.key: definition for definition in known_settings()}
    for key in (
        "bridge.admin_token", "synapse.admin_token", "appservice.hs_token", "appservice.as_token",
        "storage.postgres.dsn", "storage.postgres.password",
    ):
        assert by_key[key].sensitive and not by_key[key].editable
    for key in (
        "bridge.domain", "bridge.public_base_url", "bridge.admins", "bridge.allow_db_setting_overrides",
        "atproto.jetstream_urls", "atproto.appview_url", "atproto.plc_directory", "logging.level",
    ):
        assert not by_key[key].editable
    for key in ("atproto.catchup_minutes", "handles.reserved", "appservice.bot_display_name"):
        assert by_key[key].editable


def test_set_merge_and_reset(tmp_path):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        assert await apply_override(repository, "bridge.quote_import_policy", "always") == "always"
        assert await apply_override(repository, "atproto.catchup_minutes", 0) == 0
        assert await apply_override(repository, "appservice.other_bot_users", ["@nostr:example.org", " "]) == (
            "@nostr:example.org",
        )
        assert await repository.get_value(KEY_PREFIX + "bridge.quote_import_policy") == "always"
        merged = await effective_config(config, repository)
        assert merged.bridge.quote_import_policy == "always"
        assert merged.atproto.catchup_minutes == 0
        assert merged.appservice.other_bot_users == ("@nostr:example.org",)
        assert config.bridge.quote_import_policy == "known"  # the base is never changed
        await clear_override(repository, "bridge.quote_import_policy")
        merged = await effective_config(config, repository)
        assert merged.bridge.quote_import_policy == "known"
        assert merged.atproto.catchup_minutes == 0

    run(scenario())


def test_rejects_bad_values_and_keys(tmp_path):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        for key, value in (
            ("nope.missing", 1),
            ("bridge.domain", "evil.example"),
            ("appservice.as_token", "x"),
            ("bridge.quote_import_policy", "sometimes"),
            ("atproto.catchup_minutes", -1),
            ("atproto.catchup_minutes", True),
            ("appservice.other_bot_users", ["not an mxid"]),
            ("appservice.other_bridge_users", ["(unclosed"]),
            ("appservice.bot_avatar_mxc", "https://example.org/a.png"),
            ("appservice.command_prefix", ""),
        ):
            with pytest.raises(SettingError):
                await apply_override(repository, key, value)
        # Valid alone, but clashes with other_command_prefixes.
        with pytest.raises(SettingError):
            await apply_override(repository, "appservice.command_prefix", ";", current_config=config)
        with pytest.raises(SettingError):
            await clear_override(repository, "bridge.admins")
        assert await repository.list_values(KEY_PREFIX) == {}

    run(scenario())


def test_stale_or_unusable_rows_are_ignored(tmp_path):
    config = make_config(tmp_path)
    merged = build_effective_config(
        config,
        {
            "bridge.domain": "evil.example",  # not editable
            "gone.setting": "1",  # unknown
            "atproto.catchup_minutes": "many",  # unreadable
            "appservice.command_prefix": ";",  # clashes
            "bridge.accept_federated_knocks": "true",
        },
    )
    assert merged.bridge.domain == "example.org"
    assert merged.atproto.catchup_minutes == 5
    assert merged.appservice.command_prefix == "]"
    assert merged.bridge.accept_federated_knocks is True


def test_kill_switch_ignores_rows_without_deleting(tmp_path):
    config = make_config(tmp_path, "")
    locked = dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, allow_db_setting_overrides=False))
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        await apply_override(repository, "bridge.accept_federated_knocks", True)
        assert (await effective_config(config, repository)).bridge.accept_federated_knocks is True
        assert (await effective_config(locked, repository)).bridge.accept_federated_knocks is False
        assert await repository.get_value(KEY_PREFIX + "bridge.accept_federated_knocks") == "true"

    run(scenario())


def test_kill_switch_is_read_from_the_file(tmp_path):
    config = make_config(tmp_path, "")
    assert config.bridge.allow_db_setting_overrides is True
    path = tmp_path / "config.yaml"
    path.write_text(BASE_YAML.replace("  admin_token: operator-secret", "  allow_db_setting_overrides: false"))
    assert load_config(path).bridge.allow_db_setting_overrides is False


def test_list_values_matches_prefix_literally():
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        await repository.set_value("setting:a.b", "1")
        await repository.set_value("settingXa", "2")
        await repository.set_value("other:setting:c", "3")
        assert await repository.list_values("setting:") == {"setting:a.b": "1"}

    run(scenario())


def test_refresh_reapplies_startup_captures(tmp_path, monkeypatch):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    calls: list[str] = []

    class FakePds:
        def update_settings(self, *, handle_policy, handle_prober, relays):
            calls.append(f"pds:{relays}")

    async def fake_sync_bot_profile(synapse, cfg):
        calls.append(f"bot:{cfg.appservice.bot_display_name}")

    async def fake_room_settings(app):
        calls.append("rooms")

    async def fake_declarations(app):
        calls.append("chat")

    import bridge.chat
    import bridge.remote_accounts
    import bridge.server

    monkeypatch.setattr(bridge.server, "sync_bot_profile", fake_sync_bot_profile)
    monkeypatch.setattr(bridge.remote_accounts, "apply_room_settings", fake_room_settings)
    monkeypatch.setattr(bridge.chat, "ensure_all_declarations", fake_declarations)

    async def scenario():
        app = SimpleNamespace(state=SimpleNamespace(
            base_config=config, config=config, repository=repository, pds=FakePds(), service_client=None,
            synapse=None, background_tasks=set(),
        ))
        await apply_override(repository, "appservice.bot_display_name", "Bluesky Bridge")
        await apply_override(repository, "atproto.relays", ["https://relay.example.org"])
        await apply_override(repository, "bridge.ghost_room_join_rule", "invite")
        await apply_override(repository, "atproto.chat_allow_incoming", "all")
        await refresh_effective_config(app)
        await asyncio.gather(*app.state.background_tasks)
        assert app.state.config.bridge.ghost_room_join_rule == "invite"
        assert app.state.handle_policy is not None
        assert "bot:Bluesky Bridge" in calls and "rooms" in calls and "chat" in calls
        assert any(call.startswith("pds:") for call in calls)
        calls.clear()
        # Nothing changed: nothing re-applied.
        await refresh_effective_config(app)
        assert calls == []

    run(scenario())


def test_changed_keys_never_compares_secrets(tmp_path):
    config = make_config(tmp_path)
    other = make_config(tmp_path, "")
    assert bridge_settings.changed_keys(config, other) == set()
