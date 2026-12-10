"""Knocks from before a grant are let in once the grant is made
(``bridge.pending_knocks``).

Run with: python -m pytest tests
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from bridge import pending_knocks
from bridge.repository import RemoteAccount
from tests import test_domain_bot_invites as invites
from tests.test_identities import DAVE, run

ERIN = "@erin:matrix.org"
FRANK = "@frank:elsewhere.org"


def _setup(tmp_path):
    env = invites.build_env(tmp_path)
    hs = env.homeserver
    room = hs.add_room(invites.PRIMARY_BOT, users={invites.GHOST: 100}, members=(invites.GHOST,), invite=10)
    run(env.repository.save_remote_account(
        RemoteAccount("did:plc:ghost", "g.example.net", "https://pds", invites.GHOST, room)))
    return env, hs, room


def _invited(hs, user):
    return [c[0] for c in hs.requests("POST", "/invite") if c[2]["user_id"] == user]


def test_an_mxid_grant_lets_in_their_earlier_knock(tmp_path):
    env, hs, room = _setup(tmp_path)
    for user in (DAVE, ERIN):
        hs.set_member(room, user, "knock")
    invites.grant(env, DAVE, tier="matrix-only")
    assert run(pending_knocks.accept_pending_knocks(env.app, mxid=DAVE)) == 1
    assert _invited(hs, DAVE) == [invites.GHOST]
    assert _invited(hs, ERIN) == []


def test_no_grant_no_invite(tmp_path):
    env, hs, room = _setup(tmp_path)
    hs.set_member(room, DAVE, "knock")
    assert run(pending_knocks.accept_pending_knocks(env.app, mxid=DAVE)) == 0
    assert _invited(hs, DAVE) == []


def test_a_homeserver_grant_lets_in_its_users_earlier_knocks(tmp_path):
    env, hs, room = _setup(tmp_path)
    for user in (ERIN, FRANK):
        hs.set_member(room, user, "knock")
    invites.grant(env, "matrix.org", rule_type="homeserver", tier="matrix-only", domain="example.com")
    assert run(pending_knocks.accept_pending_knocks(env.app, homeserver="matrix.org")) == 1
    assert _invited(hs, ERIN) == [invites.DOMAIN_BOT]  # their domain's bot
    assert _invited(hs, FRANK) == []


def test_the_follow_up_says_how_many(tmp_path):
    env, hs, room = _setup(tmp_path)
    hs.set_member(room, DAVE, "knock")
    invites.grant(env, DAVE, tier="matrix-only")
    sent = AsyncMock()

    async def go():
        with patch("bridge.commands.notice", sent):
            pending_knocks.accept_pending_knocks_later(env.request, "!dm", "Let in {n}.", mxid=DAVE)
            await invites._drain(env.app)

    run(go())
    sent.assert_awaited_once_with(env.request, "!dm", "Let in 1.")
    # Nothing waiting: no follow-up.
    sent.reset_mock()

    async def again():
        with patch("bridge.commands.notice", sent):
            pending_knocks.accept_pending_knocks_later(env.request, "!dm", "Let in {n}.", mxid=ERIN)
            await invites._drain(env.app)

    run(again())
    sent.assert_not_awaited()
