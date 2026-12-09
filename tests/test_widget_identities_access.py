"""The widget's identity switcher and its admin Access page
(``/widget/api/identities``, ``/widget/api/create_profile`` with a handle,
``/widget/api/admin/grants``, ``allow``, ``disallow`` and ``revoke``), through the
same command code as ``]id``, ``]create profile`` and ``]allow``.

Run with: python -m pytest tests
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

import bridge.widget as widget
from bridge.third_party import may_use_bridge
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, CAROL, DAVE, run

NOTES = "!notes:example.org"


@pytest.fixture
def web(env):
    """``test_identities``' bridge, with the widget's routes."""
    env.app.state.base_config = env.config
    env.app.state.handle_prober = None
    env.app.state.http_client = env.app.state.service_client = None
    env.app.state.background_tasks = set()
    env.app.include_router(widget.router)
    env.client = TestClient(env.app)
    return env


env = test_identities.env


def auth(user=ALICE):
    return {"Authorization": f"Bearer {widget._new_session(user)}"}


def context(web, user=ALICE):
    return web.client.get("/widget/api/context", headers=auth(user)).json()


def create(web, handle, user=ALICE):
    return web.client.post("/widget/api/create_profile", json={"custom_id": handle}, headers=auth(user)).json()


# -- identities ---------------------------------------------------------------------------------


def test_creating_listing_and_switching_identities(web):
    assert context(web)["identities"] == [] and context(web)["handle_example"] == "name.example.org"
    first = web.client.post("/widget/api/create_profile", json={}, headers=auth()).json()
    assert first["created"] and any("alice.example.org" in m for m in first["messages"])
    second = create(web, "Work")
    assert second["created"] and any("Your active identity is still alice.example.org" in m for m in second["messages"])
    listed = web.client.get("/widget/api/identities", headers=auth()).json()["identities"]
    assert [(i["number"], i["handle"], i["active"]) for i in listed] == [
        (1, "alice.example.org", True), (2, "work.example.org", False),
    ]
    assert all(i["profile_room"] for i in listed)
    assert context(web)["identities"] == listed
    assert context(web)["max_identities"] == 5

    switched = web.client.post("/widget/api/identities/switch", json={"identity": "2"}, headers=auth()).json()
    assert switched["messages"] == ["Active identity is now work.example.org."]
    assert context(web)["own_handle"] == "work.example.org"
    by_handle = web.client.post("/widget/api/identities/switch", json={"identity": "alice"}, headers=auth()).json()
    assert by_handle["messages"] == ["Active identity is now alice.example.org."]
    missing = web.client.post("/widget/api/identities/switch", json={"identity": "9"}, headers=auth()).json()
    assert 'No identity matching "9"' in missing["messages"][0]
    for bad in ("", "list", "a b"):
        assert web.client.post("/widget/api/identities/switch", json={"identity": bad}, headers=auth()).status_code == 400


def test_a_refused_identity_says_why(web):
    web.app.state.config = dataclasses.replace(
        web.config, bridge=dataclasses.replace(web.config.bridge, max_identities_per_user=1)
    )
    create(web, "")
    refused = create(web, "two")
    assert not refused["created"] and "You already have 1 Bluesky identities" in refused["messages"][0]
    elsewhere = create(web, "x.example.com")
    assert not elsewhere["created"] and elsewhere["messages"] == ["Your handles are always on example.org."]
    assert web.client.post("/widget/api/create_profile", json={"custom_id": "a b"}, headers=auth()).status_code == 400
    # Admins are never held to the limit.
    create(web, "", user=ADMIN)
    assert create(web, "second", user=ADMIN)["created"]


def test_a_user_of_the_additional_domain_sees_their_own_domain(web):
    run(web.repository.add_third_party_allow("mxid", CAROL, "full", granted_by=ADMIN, now="t"))
    assert context(web, CAROL)["domain"] == "example.com"
    assert context(web, CAROL)["handle_example"] == "name.example.com"
    create(web, "", user=CAROL)
    assert create(web, "work.example.com", user=CAROL)["created"]
    assert [i["handle"] for i in context(web, CAROL)["identities"]] == ["carol.example.com", "work.example.com"]
    # A user of another homeserver gets the suffix theirs need.
    run(web.repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t"))
    assert context(web, DAVE)["handle_example"] == "name--matrix-org.example.org"


# -- Admin > Access -----------------------------------------------------------------------------


def test_access_is_for_admins_only(web):
    assert web.client.get("/widget/api/admin/grants", headers=auth()).status_code == 403
    for path in ("/widget/api/admin/allow", "/widget/api/admin/disallow", "/widget/api/admin/revoke"):
        assert web.client.post(path, json={"rule_type": "mxid", "value": DAVE}, headers=auth()).status_code == 403
    assert not run(may_use_bridge(web.app, DAVE))


def test_granting_and_banning_a_user(web):
    def grants():
        return web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()

    empty = grants()
    assert empty["grants"] == [] and empty["third_party_access"] is True
    assert empty["domains"] == ["example.org", "example.com"]
    allowed = web.client.post("/widget/api/admin/allow", json={"rule_type": "mxid", "value": DAVE, "domain": "example.com"},
                              headers=auth(ADMIN)).json()
    assert allowed["messages"][0].startswith(f"Allowed {DAVE} to use this bridge.")
    assert run(may_use_bridge(web.app, DAVE))
    # The handle rules know the grant's domain at once.
    assert web.app.state.handle_policy.user_domain(DAVE) == "example.com"
    [grant] = grants()["grants"]
    assert (grant["rule_type"], grant["value"], grant["tier"], grant["domain"], grant["granted_by"]) == (
        "mxid", DAVE, "full", "example.com", ADMIN
    )
    assert grant["granted_at"]

    banned = web.client.post("/widget/api/admin/disallow", json={"rule_type": "mxid", "value": DAVE}, headers=auth(ADMIN)).json()
    assert banned["messages"][0].startswith(f"Banned {DAVE}")
    assert not run(may_use_bridge(web.app, DAVE))
    assert [g["tier"] for g in grants()["grants"]] == ["banned"]
    assert web.app.state.handle_policy.user_domain(DAVE) == "example.org"
    # Unbanned by granting again.
    web.client.post("/widget/api/admin/allow", json={"rule_type": "mxid", "value": DAVE}, headers=auth(ADMIN))
    assert run(may_use_bridge(web.app, DAVE))

    for bad in ({"rule_type": "room", "value": "!x:example.org"}, {"rule_type": "mxid", "value": ""},
                {"rule_type": "mxid", "value": "@a:b c"}, {"rule_type": "mxid", "value": DAVE, "domain": "example.net"}):
        assert web.client.post("/widget/api/admin/allow", json=bad, headers=auth(ADMIN)).status_code == 400, bad
    invalid = web.client.post("/widget/api/admin/allow", json={"rule_type": "mxid", "value": "dave"}, headers=auth(ADMIN)).json()
    assert "doesn't look like a valid MXID" in invalid["messages"][0]


def test_a_homeserver_grant_is_confirmed_in_the_notifications_room(web):
    body = {"rule_type": "homeserver", "value": "Matrix.org", "domain": "example.com"}
    # Nowhere to confirm it: nothing is granted.
    nowhere = web.client.post("/widget/api/admin/allow", json=body, headers=auth(ADMIN)).json()
    assert "you have no notifications room" in nowhere["messages"][0] and web.synapse.sent == []

    run(web.repository.set_notifications_room(ADMIN, NOTES))
    asked = web.client.post("/widget/api/admin/allow", json=body, headers=auth(ADMIN)).json()
    assert asked["messages"] == ['Reply "confirm" to the bot\'s message in your notifications room to go ahead.']
    [(room, warning)] = web.synapse.sent
    assert room == NOTES and "EVERY user on matrix.org" in warning["body"]
    assert not run(may_use_bridge(web.app, DAVE))
    assert web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()["grants"] == []

    confirmed = web.say(ADMIN, "confirm", room=NOTES, reply_to="$event1")
    assert confirmed == "Allowed every user on matrix.org to use this bridge. Their new identities get handles on example.com."
    assert run(may_use_bridge(web.app, DAVE))
    [grant] = web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()["grants"]
    assert (grant["rule_type"], grant["value"], grant["domain"]) == ("homeserver", "matrix.org", "example.com")

    revoked = web.client.post("/widget/api/admin/disallow", json={"rule_type": "homeserver", "value": "matrix.org"},
                              headers=auth(ADMIN)).json()
    assert revoked["messages"][0].startswith("Removed the homeserver grant for matrix.org")
    assert not run(may_use_bridge(web.app, DAVE))


def test_revoke_deletes_a_grant_or_ban_without_banning(web):
    def grants():
        return [(g["rule_type"], g["value"], g["tier"])
                for g in web.client.get("/widget/api/admin/grants", headers=auth(ADMIN)).json()["grants"]]

    def revoke(rule_type, value, user=ADMIN):
        return web.client.post("/widget/api/admin/revoke", json={"rule_type": rule_type, "value": value}, headers=auth(user))

    # Admins only, and nothing changes for anyone else asking.
    web.client.post("/widget/api/admin/allow", json={"rule_type": "mxid", "value": DAVE}, headers=auth(ADMIN))
    assert revoke("mxid", DAVE, user=ALICE).status_code == 403
    assert grants() == [("mxid", DAVE, "full")]

    # A user's full grant: removed, not turned into a ban.
    revoked = revoke("mxid", DAVE).json()
    assert revoked["messages"][0].startswith(f"Removed the grant for {DAVE}.")
    assert grants() == [] and not run(may_use_bridge(web.app, DAVE))

    # Disallow still bans, and a ban outranks the homeserver's grant.
    run(web.repository.add_third_party_allow("homeserver", "matrix.org", "full", granted_by=ADMIN, now="2026-01-01T00:00:00+00:00"))
    banned = web.client.post("/widget/api/admin/disallow", json={"rule_type": "mxid", "value": DAVE}, headers=auth(ADMIN)).json()
    assert banned["messages"][0].startswith(f"Banned {DAVE}")
    assert grants() == [("homeserver", "matrix.org", "full"), ("mxid", DAVE, "banned")]
    assert not run(may_use_bridge(web.app, DAVE))

    # Unban (the same route) deletes the ban, so the homeserver's grant applies again.
    lifted = revoke("mxid", DAVE).json()
    assert lifted["messages"][0].startswith(f"Lifted the ban on {DAVE}.")
    assert grants() == [("homeserver", "matrix.org", "full")] and run(may_use_bridge(web.app, DAVE))

    # A homeserver grant, named in any case.
    gone = revoke("homeserver", "Matrix.org").json()
    assert gone["messages"][0].startswith("Removed the homeserver grant for matrix.org.")
    assert grants() == [] and not run(may_use_bridge(web.app, DAVE))

    # Nothing to revoke, and bad input.
    assert revoke("mxid", DAVE).json()["messages"] == [f"There is no grant or ban for {DAVE}."]
    assert revoke("room", "!x:example.org").status_code == 400
    assert "doesn't look like a valid MXID" in revoke("mxid", "dave").json()["messages"][0]
