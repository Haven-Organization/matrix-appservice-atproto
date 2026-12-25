"""``]help`` lists only what the asker may use: admins everything, local
users all but the Admin section, third parties what the command gate lets
them run (bridge.commands._visible_help_sections)."""

from __future__ import annotations

import dataclasses

from bridge import posters
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, DAVE, run

# Its fixture, used as it is.
env = test_identities.env

ADMIN_ONLY = ("]allow ", "]disallow ", "]allowed", "]refresh", "]unpublish")
EVERYDAY = ("]create profile", "]follow ", "]block ", "]widget", "]link profile", "]delete profile")


def overview(env, sender, argument=""):
    return env.say(sender, f"]help {argument}".strip())


def test_admin_sees_everything(env):
    text = overview(env, ADMIN)
    assert "]help admin" in text and "]help advanced" in text
    every = overview(env, ADMIN, "all")
    for command in ADMIN_ONLY + EVERYDAY:
        assert command in every
    assert "]allowed" in overview(env, ADMIN, "admin")


def test_local_user_sees_no_admin(env):
    text = overview(env, ALICE)
    assert "]help admin" not in text and "Admin" not in text
    for section in ("profile", "general", "advanced", "danger"):
        assert f"]help {section}" in text
    every = overview(env, ALICE, "all")
    for command in ADMIN_ONLY:
        assert command not in every
    for command in EVERYDAY:
        assert command in every
    # Hidden: answered as an unknown section, the overview.
    assert overview(env, ALICE, "admin") == overview(env, ALICE, "nonsense") == text


def test_granted_third_party_sees_what_a_local_user_does(env):
    run(env.repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t"))
    assert overview(env, DAVE) == overview(env, ALICE)
    assert overview(env, DAVE, "all") == overview(env, ALICE, "all")
    assert overview(env, DAVE, "admin") == overview(env, DAVE)


def _restricted(env, sender):
    text = overview(env, sender)
    for section in ("advanced", "admin"):
        assert f"]help {section}" not in text
    for section in ("profile", "general", "danger"):
        assert f"]help {section}" in text
    every = overview(env, sender, "all")
    for command in ("]help", "]posters", "]delete profile"):
        assert command in every
    for command in ADMIN_ONLY + ("]create profile", "]follow ", "]block ", "]widget", "]link profile",
                                 "]repost", "]republish", "]set ", "]chat "):
        assert command not in every
    assert overview(env, sender, "advanced") == text
    assert "]delete profile" in overview(env, sender, "danger")
    assert "]link profile" not in overview(env, sender, "danger")


def test_ungranted_third_party_sees_only_ungated_commands(env):
    _restricted(env, DAVE)


def test_banned_third_party_sees_only_ungated_commands(env):
    run(env.repository.add_third_party_allow("homeserver", "matrix.org", "full", granted_by=ADMIN, now="t"))
    run(env.repository.set_third_party_ban(DAVE, granted_by=ADMIN, now="t"))
    _restricted(env, DAVE)


def test_third_party_access_off_hides_gated_commands(env):
    run(env.repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t"))
    env.app.state.config = dataclasses.replace(
        env.config, bridge=dataclasses.replace(env.config.bridge, third_party_access=False))
    _restricted(env, DAVE)


def test_allowed_poster_sees_repost(env, monkeypatch):
    async def poster(app, sender, room_id):
        return object()

    monkeypatch.setattr(posters, "poster_room_account", poster)
    every = overview(env, DAVE, "all")
    assert "]repost" in every and "]republish" in every and "]follow " not in every
