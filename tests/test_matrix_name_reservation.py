"""A handle that is another Matrix user's name on its domain's homeserver
(``alice.example.org`` while ``@alice:example.org`` exists) is kept for
that user, as the ActivityPub and Nostr bridges keep theirs, and a user of
another homeserver never gets a plain label on any domain
(bridge.handle_provisioning, bridge.domains).

Run with: python -m pytest tests
"""

from __future__ import annotations

import pytest

from bridge.atproto.handles import RejectionKind
from bridge.domains import build_handle_domains
from bridge.handle_provisioning import HandleRejected, claim_handle_for_user, matrix_user_exists
from bridge.new_profile import NewProfile, _identity_problem
from bridge.repository import ThirdPartyAllow
from bridge.sqlite_repository import SqliteBridgeRepository
from bridge.synapse_client import SynapseError
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, CAROL, DAVE, make_config, run

env = test_identities.env

BOB = "@bob:example.org"
EXISTING = {ALICE, CAROL, "@zoe:example.com"}


async def exists(mxid: str) -> bool:
    return mxid in EXISTING


def test_whose_name_a_label_is(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    assert policy.matrix_user_for_label("alice") == ALICE
    assert policy.matrix_user_for_label("zoe@example.com") == "@zoe:example.com"
    assert policy.matrix_user_for_label("zoe@example.net") is None  # not a domain of this bridge


def test_another_users_name_is_theirs(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    repository = SqliteBridgeRepository(":memory:")

    def claim(user, label):
        return claim_handle_for_user(repository, policy, None, matrix_user_id=user, label=label, user_exists=exists)

    async def scenario():
        for user, label in ((BOB, "alice"), (ALICE, "zoe@example.com"), (CAROL, "zoe@example.com")):
            with pytest.raises(HandleRejected) as kept:
                await claim(user, label)
            assert kept.value.rejection.kind in (RejectionKind.TAKEN, RejectionKind.INVALID)
        with pytest.raises(HandleRejected) as kept:
            await claim(CAROL, "zoe@example.com")
        assert "reserved for @zoe:example.com" in kept.value.rejection.message
        # Their own name, and a name nobody has, are fine.
        assert (await claim(ALICE, "alice")).label == "alice"
        assert (await claim(BOB, "nobody")).label == "nobody"
        assert (await claim(CAROL, "carol@example.com")).label == "carol@example.com"
        # Without a way to look users up nothing is kept, as before.
        assert (await claim_handle_for_user(repository, policy, None, matrix_user_id=BOB, label="zoe")).label == "zoe"

    run(scenario())


def test_a_third_party_never_gets_a_plain_label(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    policy.set_grants([ThirdPartyAllow("mxid", DAVE, "full", ADMIN, "t", "example.com")])
    for wanted in ("alice", "zoe", "zoe.example.com", "zoe@example.com", "dave"):
        label = policy.requested_label(DAVE, wanted)
        assert label is not None and label.endswith("--matrix-org@example.com")
    for plain in ("zoe@example.com", "dave@example.com", "dave", "alice"):
        assert policy.namespace_problem(DAVE, plain).kind is RejectionKind.INVALID
    assert policy.default_label(DAVE) == "dave--matrix-org@example.com"


def test_matrix_user_exists_asks_for_the_profile():
    class Synapse:
        async def get_profile(self, mxid):
            if mxid == ALICE:
                return {}
            raise SynapseError(404 if mxid == BOB else 403, "M_FORBIDDEN", "nope")

    check = matrix_user_exists(Synapse())
    # A homeserver that won't say doesn't block the name.
    assert (run(check(ALICE)), run(check(BOB)), run(check("@hidden:example.org"))) == (True, False, False)


def wanted(custom_id: str) -> NewProfile:
    return NewProfile(custom_id=custom_id, room_id="", sync=False, display_name=None, bio=None, avatar_mxc=None,
                      banner_mxc=None, dry_run=True)


def test_create_profile_checks_it(env):
    # The stand-in homeserver has a profile for everyone.
    problem, label = run(_identity_problem(env.app, BOB, wanted("alice")))
    assert label == "alice" and problem == "'alice.example.org' is reserved for @alice:example.org."
    assert run(_identity_problem(env.app, ALICE, wanted("alice"))) == (None, "alice")
    # And the command, through the PDS.
    env.app.state.pds._user_exists = matrix_user_exists(env.synapse)
    assert "is reserved for @alice:example.org" in env.say(BOB, "]create profile alice")
    assert "Created your Bluesky identity alice.example.org" in env.say(ALICE, "]create profile")
