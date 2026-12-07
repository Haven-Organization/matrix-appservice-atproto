"""One homeserver under several server names: an additional domain whose
``matrix_server_name`` is ``same_homeserver`` makes its users local users
of the bridge, exactly like the primary server's (bridge.third_party,
bridge.widget's sign-in, bridge.domains' handles). Without it, or with no
additional domains at all, nothing changes.

Run with: python -m pytest tests
"""

from __future__ import annotations

import dataclasses

import pytest
from fastapi.testclient import TestClient

import bridge.widget as widget
from bridge.additional_domains import parse
from bridge.third_party import is_local_user, is_third_party, local_servers_text, may_use_bridge
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, CAROL, DAVE, run

env = test_identities.env


def with_same_homeserver(config, same: bool):
    domains = tuple(dataclasses.replace(d, same_homeserver=same) for d in config.bridge.additional_domains)
    return dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, additional_domains=domains))


def without_additional_domains(config):
    return dataclasses.replace(config, bridge=dataclasses.replace(config.bridge, additional_domains=()))


@pytest.fixture
def local(env):
    """``test_identities``' bridge, with example.com another name of its
    homeserver, and the widget's routes."""
    env.config = env.app.state.config = with_same_homeserver(env.config, True)
    env.app.state.base_config = env.config
    env.app.state.handle_prober = None
    env.app.state.http_client = env.app.state.service_client = None
    env.app.state.background_tasks = set()
    env.app.include_router(widget.router)
    env.client = TestClient(env.app)
    return env


def sign_in(env, server, user):
    env.openid_hosts = []

    async def verify(token, *, host=None):
        env.openid_hosts.append(host)
        return user if token == "good" else None

    env.synapse.verify_openid_token = verify
    return env.client.post("/widget/api/session", json={"access_token": "good", "matrix_server_name": server})


def context(env, user):
    headers = {"Authorization": f"Bearer {widget._new_session(user)}"}
    return env.client.get("/widget/api/context", headers=headers).json()


# -- who is local -----------------------------------------------------------------------------


def test_same_homeserver_defaults_to_having_a_bot():
    def entry(**extra):
        raw = [{"domain": "example.com", "public_base_url": "https://bridge.example.com", **extra}]
        return parse(raw, primary_domain="example.org", primary_base_url="https://pds.example.org")[0]

    assert not entry().same_homeserver
    assert entry(as_token="a", hs_token="h").same_homeserver
    assert not entry(as_token="a", hs_token="h", same_homeserver=False).same_homeserver
    assert entry(same_homeserver=True).same_homeserver


def test_an_additional_domain_user_is_local(local):
    config = local.config
    assert is_local_user(config, CAROL) and not is_third_party(config, CAROL)
    assert is_local_user(config, "@Carol:Example.COM")
    assert is_third_party(config, DAVE)
    assert local_servers_text(config) == "example.org and example.com"
    assert run(may_use_bridge(local.app, CAROL))  # no grant needed
    assert not run(may_use_bridge(local.app, DAVE))


def test_without_same_homeserver_they_stay_third_parties(env):
    config = with_same_homeserver(env.config, False)
    env.app.state.config = config
    assert is_third_party(config, CAROL) and local_servers_text(config) == "example.org"
    assert not run(may_use_bridge(env.app, CAROL))
    run(env.repository.add_third_party_allow("mxid", CAROL, "full", granted_by=ADMIN, now="t"))
    assert run(may_use_bridge(env.app, CAROL))


def test_no_additional_domains_is_unchanged(env):
    config = without_additional_domains(with_same_homeserver(env.config, True))
    env.app.state.config = config
    assert is_local_user(config, ALICE) and is_third_party(config, CAROL)
    assert local_servers_text(config) == "example.org"
    assert run(may_use_bridge(env.app, ALICE)) and not run(may_use_bridge(env.app, CAROL))


# -- commands and handles ------------------------------------------------------------------------


def test_a_local_additional_domain_user_gets_a_plain_handle_on_their_domain(local):
    policy = local.app.state.handle_policy
    label = policy.default_label(CAROL)
    assert label == "carol@example.com" and policy.handle_for_label(label) == "carol.example.com"
    assert policy.namespace_problem(CAROL, label) is None and policy.check(label) is None
    assert policy.requested_label(CAROL, "work") == "work@example.com"
    assert "Created your Bluesky identity carol.example.com" in local.say(CAROL, "]create profile")
    assert "Created your Bluesky identity work.example.com" in local.say(CAROL, "]create profile work")


def test_a_third_party_still_needs_a_grant(local):
    assert "Commands are only available to users on example.org and example.com." in local.say(DAVE, "]create profile")
    run(local.repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t"))
    assert "dave--matrix-org.example.org" in local.say(DAVE, "]create profile")


# -- the widget ----------------------------------------------------------------------------------


def test_widget_sign_in_on_another_name_of_this_homeserver(local):
    signed_in = sign_in(local, "example.com", CAROL).json()
    assert signed_in["matrix_user_id"] == CAROL and signed_in["outsider"] is False
    # The homeserver is asked under the name the token was issued for.
    assert local.openid_hosts == ["example.com"]
    profile = context(local, CAROL)["profile"]
    assert profile["access"] == "eligible" and profile["handle"] == "@carol.example.com" and profile["problem"] is None
    # The primary name works as before.
    assert sign_in(local, "example.org", ALICE).json()["outsider"] is False
    assert local.openid_hosts == [None]
    # The homeserver must vouch for a user of one of its own names.
    assert sign_in(local, "example.com", DAVE).status_code == 403


def test_widget_sign_in_without_same_homeserver(env):
    env.app.state.config = with_same_homeserver(env.config, False)
    env.app.include_router(widget.router)
    env.client = TestClient(env.app)
    refused = sign_in(env, "example.com", CAROL)
    assert refused.status_code == 403 and "accounts on example.org." in refused.json()["detail"]
    assert sign_in(env, "example.org", ALICE).json()["outsider"] is False
