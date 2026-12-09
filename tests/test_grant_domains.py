"""A grant naming the domain its users' new handles go on (``]allow ...
domain <d>``, ``third_party_allowlist.domain``; see ``bridge.domains``)."""

from __future__ import annotations

import sqlite3

from bridge.domains import build_handle_domains, refresh_grant_domains
from bridge.grants import _parse
from bridge.repository import ThirdPartyAllow
from bridge.sqlite_repository import SqliteBridgeRepository
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, CAROL, DAVE, make_config, run

# Its fixture, used as it is.
env = test_identities.env

ERIN = "@erin:matrix.org"
DOMAINS = ["example.org", "example.com"]


def grant(rule_type, value, domain=None, tier="full"):
    return ThirdPartyAllow(rule_type, value, tier, ADMIN, "t", domain)


# -- parsing ----------------------------------------------------------------------------------


def test_parse():
    usage = "usage"
    assert _parse("mxid @dave:matrix.org", usage, DOMAINS) == ("mxid", DAVE, None, "full")
    assert _parse("mxid @dave:matrix.org full", usage, DOMAINS) == ("mxid", DAVE, None, "full")
    assert _parse("mxid @dave:matrix.org domain Example.COM.", usage, DOMAINS) == ("mxid", DAVE, "example.com", "full")
    assert _parse("homeserver Matrix.org full domain example.org", usage, DOMAINS) == (
        "homeserver", "matrix.org", "example.org", "full"
    )
    assert _parse("homeserver matrix.org domain example.com full", usage, DOMAINS) == (
        "homeserver", "matrix.org", "example.com", "full"
    )
    assert _parse("mxid @dave:matrix.org Matrix-Only", usage, DOMAINS) == ("mxid", DAVE, None, "matrix-only")
    assert _parse("homeserver matrix.org matrix-only domain example.com", usage, DOMAINS) == (
        "homeserver", "matrix.org", "example.com", "matrix-only"
    )
    assert _parse("mxid @dave:matrix.org domain example.net", usage, DOMAINS) == (
        "example.net isn't one of this bridge's domains (example.org, example.com)."
    )
    for bad in ("mxid @dave:matrix.org domain", "mxid @dave:matrix.org full full", "mxid @dave:matrix.org banned",
                "mxid @dave:matrix.org full matrix-only", "mxid @dave:matrix.org shadow",
                "mxid @dave:matrix.org domain example.com domain example.org", "room !x:example.org"):
        assert _parse(bad, usage, DOMAINS) == usage
    # ]disallow takes no domain.
    assert _parse("homeserver matrix.org domain example.com", usage) == usage
    assert _parse("homeserver matrix.org", usage) == ("homeserver", "matrix.org", None, "full")


# -- which domain -----------------------------------------------------------------------------


def test_precedence(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    assert policy.user_domain(DAVE) == "example.org"
    assert policy.default_label(DAVE) == "dave--matrix-org"
    # A homeserver grant's domain.
    policy.set_grants([grant("homeserver", "matrix.org", "example.com")])
    assert policy.user_domain(DAVE) == policy.user_domain(ERIN) == "example.com"
    assert policy.default_label(DAVE) == "dave--matrix-org@example.com"
    # The user's own grant beats it, and may name the primary.
    policy.set_grants([grant("homeserver", "matrix.org", "example.com"), grant("mxid", DAVE, "example.org")])
    assert policy.user_domain(DAVE) == "example.org" and policy.default_label(DAVE) == "dave--matrix-org"
    assert policy.user_domain(ERIN) == "example.com"
    # Their own grant naming none falls back to the homeserver's.
    policy.set_grants([grant("homeserver", "matrix.org", "example.com"), grant("mxid", DAVE)])
    assert policy.user_domain(DAVE) == "example.com"
    # A homeserver's own domain beats any grant, as do local users'.
    policy.set_grants([grant("mxid", CAROL, "example.org"), grant("homeserver", "example.com", "example.org"),
                       grant("mxid", ALICE, "example.com")])
    assert policy.user_domain(CAROL) == "example.com" and policy.default_label(CAROL) == "carol@example.com"
    assert policy.user_domain(ALICE) == "example.org" and policy.default_label(ALICE) == "alice"
    # A ban, or a domain the bridge no longer has, names nothing.
    policy.set_grants([grant("mxid", DAVE, "example.com", tier="banned"), grant("homeserver", "matrix.org", "example.net")])
    assert policy.user_domain(DAVE) == "example.org"


def test_labels_on_the_chosen_domain(tmp_path):
    policy = build_handle_domains(make_config(tmp_path))
    policy.set_grants([grant("mxid", DAVE, "example.com")])
    assert policy.requested_label(DAVE, "Work") == "work--matrix-org@example.com"
    assert policy.requested_label(DAVE, "work.example.com") == "work--matrix-org@example.com"
    assert policy.requested_label(DAVE, "work.example.org") is None
    assert policy.namespace_problem(DAVE, "dave--matrix-org@example.com") is None
    # A grantee never gets a plain name there: that is the domain's own users'.
    assert policy.namespace_problem(DAVE, "dave@example.com").kind.name == "INVALID"
    assert policy.namespace_problem(DAVE, "dave--matrix-org").kind.name == "INVALID"
    assert policy.namespace_problem(DAVE, "x--y@example.com").kind.name == "INVALID"
    # Everyone else is as before.
    assert policy.requested_label(ERIN, "work") == "work--matrix-org"
    assert policy.namespace_problem(ERIN, "work@example.com").kind.name == "INVALID"


# -- storage ----------------------------------------------------------------------------------


def test_stored_domain():
    repository = SqliteBridgeRepository(":memory:")

    async def scenario():
        rows = repository.list_third_party_allows
        await repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t", domain="example.com")
        assert [g.domain for g in await rows()] == ["example.com"]
        # Granting again without a domain keeps it, with one changes it.
        await repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t2")
        assert [(g.domain, g.granted_at) for g in await rows()] == [("example.com", "t2")]
        await repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t", domain="example.org")
        assert [g.domain for g in await rows()] == ["example.org"]
        # A ban clears it, and lifting the ban doesn't bring it back.
        await repository.set_third_party_ban(DAVE, granted_by=ADMIN, now="t")
        assert [(g.tier, g.domain) for g in await rows()] == [("banned", None)]
        await repository.add_third_party_allow("mxid", DAVE, "full", granted_by=ADMIN, now="t")
        assert [(g.tier, g.domain) for g in await rows()] == [("full", None)]
        assert await repository.resolve_third_party_tier(mxid=DAVE, homeserver="matrix.org") == "full"

    run(scenario())


def test_sqlite_adds_the_column_to_an_old_table(tmp_path):
    path = tmp_path / "bridge.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE third_party_allowlist (rule_type TEXT NOT NULL, value TEXT NOT NULL, tier TEXT NOT NULL, "
            "granted_by TEXT NOT NULL, granted_at TEXT NOT NULL, PRIMARY KEY (rule_type, value));"
            "INSERT INTO third_party_allowlist VALUES ('homeserver', 'matrix.org', 'full', '@admin:example.org', 't');"
        )
    for _ in range(2):  # and starting again changes nothing
        repository = SqliteBridgeRepository(path)
        assert run(repository.list_third_party_allows()) == [grant("homeserver", "matrix.org")]
        run(repository.close())
    repository = SqliteBridgeRepository(path)
    run(repository.add_third_party_allow("homeserver", "matrix.org", "full", granted_by=ADMIN, now="t", domain="example.com"))
    assert run(repository.list_third_party_allows()) == [grant("homeserver", "matrix.org", "example.com")]
    run(repository.close())


def test_postgres_adds_the_column(monkeypatch):
    from bridge import postgres_repository

    executed = []

    class Cursor:
        def execute(self, statement, params=None):
            executed.append(str(statement))

        def fetchall(self):
            return []

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            pass

        def rollback(self):
            pass

    monkeypatch.setattr(postgres_repository.PostgresBridgeRepository, "_connect_at_startup", lambda self: Connection())
    postgres_repository.PostgresBridgeRepository("postgresql://example.org/bridge")
    assert 'ALTER TABLE third_party_allowlist ADD COLUMN IF NOT EXISTS domain TEXT COLLATE "C"' in executed
    schema = postgres_repository.postgres_schema()
    assert 'domain TEXT COLLATE "C",\n    PRIMARY KEY (rule_type, value)' in schema
    # The upsert, as Postgres gets it.
    assert "CASE WHEN %s THEN third_party_allowlist.domain ELSE excluded.domain END" in postgres_repository._translate(
        "CASE WHEN ? THEN third_party_allowlist.domain ELSE excluded.domain END"
    )


# -- commands ---------------------------------------------------------------------------------


def test_a_granted_user_on_the_additional_domain(env):
    assert env.say(ADMIN, "]allow mxid @dave:matrix.org domain example.net") == (
        "example.net isn't one of this bridge's domains (example.org, example.com)."
    )
    assert not run(env.repository.list_third_party_allows())
    # An identity made before the grant named a domain stays where it is.
    env.say(ADMIN, "]allow mxid @dave:matrix.org")
    assert "Created your Bluesky identity dave--matrix-org.example.org" in env.say(DAVE, "]create profile")
    answer = env.say(ADMIN, "]allow mxid @dave:matrix.org full domain example.com")
    assert answer.startswith("Allowed @dave:matrix.org to use this bridge. Their new identities get handles on example.com")
    assert env.app.state.handle_policy.user_domain(DAVE) == "example.com"
    assert "Created your Bluesky identity work--matrix-org.example.com" in env.say(DAVE, "]create profile work")
    assert "Created your Bluesky identity dave--matrix-org.example.com" in env.say(DAVE, "]create profile")
    labels = [a.label for a in run(env.repository.list_accounts_for_user(DAVE))]
    assert labels == ["dave--matrix-org", "work--matrix-org@example.com", "dave--matrix-org@example.com"]
    assert "Your handles are always on example.com" in env.say(DAVE, "]create profile x.example.org")
    # Re-running without a domain keeps it; ]allowed shows it.
    env.say(ADMIN, "]allow mxid @dave:matrix.org")
    assert "- @dave:matrix.org: full, domain example.com (by @admin:example.org)" in env.say(ADMIN, "]allowed")
    # A ban drops it at once, in memory too.
    env.say(ADMIN, "]disallow mxid @dave:matrix.org")
    assert env.app.state.handle_policy.user_domain(DAVE) == "example.org"
    assert "- @dave:matrix.org: banned (by @admin:example.org)" in env.say(ADMIN, "]allowed")


def test_a_users_own_homeserver_domain_wins(env):
    answer = env.say(ADMIN, "]allow mxid @carol:example.com domain example.org")
    assert "Their handles stay on example.com, their homeserver's own domain." in answer
    assert "Created your Bluesky identity carol.example.com" in env.say(CAROL, "]create profile")


def test_a_homeserver_grant_carries_its_domain_through_the_confirm(env):
    warning = env.say(ADMIN, "]allow homeserver matrix.org domain example.com")
    assert "EVERY user on matrix.org" in warning and "Their new identities get handles on example.com." in warning
    assert env.app.state.handle_policy.user_domain(ERIN) == "example.org"
    event_id = f"$event{len(env.synapse.sent)}"
    assert env.say(ADMIN, "confirm", reply_to=event_id) == (
        "Allowed every user on matrix.org to use this bridge. Their new identities get handles on example.com."
    )
    assert env.app.state.handle_policy.user_domain(ERIN) == "example.com"
    assert "Created your Bluesky identity erin--matrix-org.example.com" in env.say(ERIN, "]create profile")
    # The user's own grant beats the homeserver's.
    env.say(ADMIN, "]allow mxid @dave:matrix.org domain example.org")
    assert "Created your Bluesky identity dave--matrix-org.example.org" in env.say(DAVE, "]create profile")
    assert "- matrix.org: full, domain example.com" in env.say(ADMIN, "]allowed")
    env.say(ADMIN, "]disallow homeserver matrix.org")
    assert env.app.state.handle_policy.user_domain(ERIN) == "example.org"
    # Erin's identity stays on example.com.
    assert [a.label for a in run(env.repository.list_accounts_for_user(ERIN))] == ["erin--matrix-org@example.com"]


def test_refresh_reloads_from_the_database(env):
    run(env.repository.add_third_party_allow("homeserver", "matrix.org", "full", granted_by=ADMIN, now="t",
                                             domain="example.com"))
    assert env.app.state.handle_policy.user_domain(ERIN) == "example.org"  # not yet loaded
    run(refresh_grant_domains(env.app))
    assert env.app.state.handle_policy.user_domain(ERIN) == "example.com"


def test_rebuilt_handle_rules_keep_the_grants(env):
    import dataclasses

    from bridge.bridge_settings import reapply_settings

    env.say(ADMIN, "]allow mxid @dave:matrix.org domain example.com")
    previous = env.config
    handles = dataclasses.replace(previous.handles, reserved=[*previous.handles.reserved, "extra"])
    env.app.state.config = dataclasses.replace(previous, handles=handles)
    env.app.state.service_client = None
    old = env.app.state.handle_policy
    run(reapply_settings(env.app, previous))
    assert env.app.state.handle_policy is not old
    assert env.app.state.handle_policy.user_domain(DAVE) == "example.com"
