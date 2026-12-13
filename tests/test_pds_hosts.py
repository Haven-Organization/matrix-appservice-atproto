"""One PDS per address: an account on an additional domain is hosted at
that domain's public_base_url (bridge.pds, bridge.atproto.xrpc,
bridge.atproto.firehose). Its DID document names that address, each
address has its own did:web, describeServer, repositories and firehose,
and the primary is unchanged. Against an in-memory database.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge.additional_domains import AdditionalDomainHosts
from bridge.atproto import cbor
from bridge.atproto.firehose import Firehose
from bridge.atproto.xrpc import pds_error_handler, router as xrpc_router
from bridge.domains import build_handle_domains
from bridge.pds import Pds, PdsError, registered_endpoint
from bridge.record_sources import RecordSources
from bridge.server import additional_domain_path
from bridge.sqlite_repository import SqliteBridgeRepository
from tests.test_identities import make_config

PRIMARY = "https://pds.example.org"
SECOND = "https://bridge.example.com"
ALICE = "@alice:example.org"
CAROL = "@carol:example.com"
RELAY = "https://relay.example.net"


def run(coroutine):
    return asyncio.run(coroutine)


class FakeResponse:
    status_code = 200
    text = "ok"


class FakeHttp:
    def __init__(self) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.gets: list[tuple[str, dict]] = []
        # DIDs the relay answers RepoNotFound for.
        self.unknown: set[str] = set()

    async def post(self, url, json=None):
        self.posts.append((url, json))
        return FakeResponse()

    async def get(self, url, params=None):
        self.gets.append((url, params))
        return FakeRepoStatus((params or {}).get("did") in self.unknown)


class FakeRepoStatus:
    def __init__(self, unknown: bool) -> None:
        self.status_code = 400 if unknown else 200
        self._body = {"error": "RepoNotFound", "message": "account not found"} if unknown else {"active": True}

    def json(self):
        return self._body


def make_pds(env, firehose: Firehose) -> Pds:
    return Pds(
        repository=env.repository, firehose=firehose, sources=RecordSources(), handle_policy=env.policy,
        handle_prober=None, http_client=env.http, public_base_url=PRIMARY,
        plc_directory="https://plc.example.org", relays=[RELAY],
    )


@pytest.fixture
def env(tmp_path):
    config = make_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    env = SimpleNamespace(config=config, repository=repository, policy=build_handle_domains(config), http=FakeHttp())
    env.firehose = Firehose(repository)
    env.pds = pds = make_pds(env, env.firehose)
    env.alice = run(pds.create_account(ALICE, register=False))
    env.carol = run(pds.create_account(CAROL, label="carol@example.com", register=False))
    # Created before accounts on an additional domain had an address of
    # their own: registered with the primary's.
    operation = json.loads(env.carol.genesis_operation)
    operation["services"]["atproto_pds"]["endpoint"] = PRIMARY
    env.legacy = dataclasses.replace(
        env.carol, did="did:plc:legacy", label="old@example.com", genesis_operation=json.dumps(operation)
    )
    run(repository.create_account(env.legacy))

    app = FastAPI()
    app.include_router(xrpc_router)
    app.add_exception_handler(PdsError, pds_error_handler)
    app.state.config = config
    app.state.repository = repository
    app.state.handle_policy = env.policy
    app.state.pds = pds
    app.state.firehose = env.firehose
    app.state.additional_domain_paths = additional_domain_path
    app.add_middleware(AdditionalDomainHosts)

    @app.post("/accounts")
    async def private():
        return {"private": True}

    env.app = app
    client = TestClient(app)

    def get(path, host, **params):
        return client.get(path, params=params, headers={"host": host})

    env.client, env.get = client, get
    return env


def test_new_accounts_name_their_domains_address(env):
    assert registered_endpoint(env.alice) == PRIMARY
    assert registered_endpoint(env.carol) == SECOND
    assert json.loads(env.carol.genesis_operation)["alsoKnownAs"] == ["at://carol.example.com"]
    service = env.pds.did_document(env.carol)["service"][0]
    assert service["serviceEndpoint"] == SECOND
    assert env.pds.did_document(env.alice)["service"][0]["serviceEndpoint"] == PRIMARY
    # Who hosts whom: an account stays where it was registered.
    assert env.pds.hosting_base_url(env.alice) == PRIMARY
    assert env.pds.hosting_base_url(env.carol) == SECOND
    assert env.pds.hosting_base_url(env.legacy) == PRIMARY
    assert env.pds.did_document(env.legacy)["service"][0]["serviceEndpoint"] == PRIMARY
    # Registered at an address no longer served: its domain's address.
    gone = dataclasses.replace(env.carol, genesis_operation=env.carol.genesis_operation.replace(SECOND, "https://old.example.net"))
    assert env.pds.hosting_base_url(gone) == SECOND


def test_startup_check_compares_each_account_with_its_domain(env):
    mismatched = run(env.pds.accounts_on_other_endpoint())
    assert [(account.did, endpoint, expected) for account, endpoint, expected in mismatched] == [
        ("did:plc:legacy", PRIMARY, SECOND)
    ]


def test_describe_server_and_did_web_per_address(env):
    primary = env.get("/xrpc/com.atproto.server.describeServer", "pds.example.org").json()
    assert primary["did"] == "did:web:pds.example.org"
    assert primary["availableUserDomains"] == [".example.org"]
    second = env.get("/xrpc/com.atproto.server.describeServer", "bridge.example.com").json()
    assert second["did"] == "did:web:bridge.example.com"
    assert second["availableUserDomains"] == [".example.com"]
    # Any other host is the primary.
    assert env.get("/xrpc/com.atproto.server.describeServer", "alice.example.org").json() == primary

    doc = env.get("/.well-known/did.json", "bridge.example.com").json()
    assert doc["id"] == "did:web:bridge.example.com"
    assert doc["service"][0]["serviceEndpoint"] == SECOND
    doc = env.get("/.well-known/did.json", "pds.example.org:443").json()
    assert doc["id"] == "did:web:pds.example.org"
    assert doc["service"][0]["serviceEndpoint"] == PRIMARY
    assert env.get("/.well-known/did.json", "alice.example.org").status_code == 404


def test_repo_endpoints_answer_only_for_their_own_accounts(env):
    hosts = {env.alice.did: "pds.example.org", env.legacy.did: "pds.example.org", env.carol.did: "bridge.example.com"}
    for did, host in hosts.items():
        other = "bridge.example.com" if host == "pds.example.org" else "pds.example.org"
        for path in (
            "/xrpc/com.atproto.sync.getLatestCommit",
            "/xrpc/com.atproto.sync.getRepoStatus",
            "/xrpc/com.atproto.sync.getRepo",
            "/xrpc/com.atproto.sync.listBlobs",
        ):
            assert env.get(path, host, did=did).status_code == 200, (path, did)
            refused = env.get(path, other, did=did)
            assert refused.status_code == 400 and refused.json()["error"] == "RepoNotFound", (path, did)
        assert env.get("/xrpc/com.atproto.repo.describeRepo", host, repo=did).status_code == 200
        assert env.get("/xrpc/com.atproto.repo.describeRepo", other, repo=did).json()["error"] == "RepoNotFound"
        params = {"repo": did, "collection": "app.bsky.feed.post"}
        assert env.get("/xrpc/com.atproto.repo.listRecords", other, **params).json()["error"] == "RepoNotFound"
        params = {"repo": did, "collection": "app.bsky.feed.post", "rkey": "x"}
        assert env.get("/xrpc/com.atproto.repo.getRecord", other, **params).json()["error"] == "RepoNotFound"
        params = {"did": did, "cid": "bafkreigh2akiscaildc"}
        assert env.get("/xrpc/com.atproto.sync.getBlob", other, **params).json()["error"] == "RepoNotFound"
    # By handle too.
    assert env.get("/xrpc/com.atproto.repo.describeRepo", "bridge.example.com", repo="carol.example.com").json()["did"] == env.carol.did
    assert env.get("/xrpc/com.atproto.repo.describeRepo", "pds.example.org", repo="carol.example.com").status_code == 400

    def listed(host):
        return {repo["did"] for repo in env.get("/xrpc/com.atproto.sync.listRepos", host).json()["repos"]}

    assert listed("pds.example.org") == {env.alice.did, env.legacy.did}
    assert listed("alice.example.org") == {env.alice.did, env.legacy.did}
    assert listed("bridge.example.com") == {env.carol.did}


def test_an_additional_address_serves_the_pds_and_nothing_private(env):
    for host in ("bridge.example.com", "pds.example.org"):
        assert env.get("/xrpc/com.atproto.server.describeServer", host).status_code == 200
    assert env.client.post("/accounts", headers={"host": "bridge.example.com"}).status_code == 404
    assert env.client.post("/accounts", headers={"host": "pds.example.org"}).status_code == 200
    assert additional_domain_path("/media/example.org/abc")
    assert additional_domain_path("/widget/api/context")
    assert not additional_domain_path("/.well-known/atproto-did")
    assert not additional_domain_path("/_matrix/app/v1/transactions/1")


def _repo_of(frame: bytes) -> tuple[str, int, str]:
    header, offset = cbor.decode_prefix(frame)
    body = cbor.decode(frame[offset:])
    return header["t"], body["seq"], body.get("repo") or body["did"]


async def _read_until(stream, sentinel_did: str, sentinel_type: str = "#commit") -> list[tuple[str, int, str]]:
    seen = []
    while True:
        event = _repo_of(await asyncio.wait_for(stream.__anext__(), 2))
        seen.append(event)
        if event[0] == sentinel_type and event[2] == sentinel_did:
            return seen


def _post(pds: Pds, did: str, rkey: str):
    record = {"$type": "app.bsky.feed.post", "text": rkey, "createdAt": "2026-01-01T00:00:00Z"}
    return pds.put_record(did, "app.bsky.feed.post", rkey, record)


def test_firehose_streams_each_address_its_own_accounts(env):
    async def scenario():
        streams = {base: env.firehose.subscribe(0, base) for base in (PRIMARY, SECOND)}
        firsts = {base: await stream.__anext__() for base, stream in streams.items()}
        # Live events, one for each address, then a last one to stop at.
        await _post(env.pds, env.carol.did, "a")
        await _post(env.pds, env.alice.did, "b")
        await _post(env.pds, env.carol.did, "c")
        await _post(env.pds, env.alice.did, "d")
        seen = {}
        for base, stream in streams.items():
            own = env.alice.did if base == PRIMARY else env.carol.did
            # Stop at the last post of the address's own account.
            events = [_repo_of(firsts[base])]
            while True:
                event = _repo_of(await asyncio.wait_for(stream.__anext__(), 2))
                events.append(event)
                if event[0] == "#commit" and event[2] == own and sum(e[2] == own and e[0] == "#commit" for e in events) == 3:
                    break
            seen[base] = events
            await stream.aclose()
        return seen

    seen = run(scenario())
    assert {did for _t, _s, did in seen[PRIMARY]} == {env.alice.did}
    assert {did for _t, _s, did in seen[SECOND]} == {env.carol.did}
    # Both from the one sequence: increasing, with gaps where the other
    # address's events were.
    for events in seen.values():
        seqs = [seq for _t, seq, _d in events]
        assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert not {seq for _t, seq, _d in seen[PRIMARY]} & {seq for _t, seq, _d in seen[SECOND]}


def test_firehose_replay_after_a_restart_is_filtered_too(env):
    async def scenario():
        await _post(env.pds, env.carol.did, "a")
        await _post(env.pds, env.alice.did, "b")
        # A restart: nothing buffered, the sequence kept in the database.
        firehose = Firehose(env.repository)
        pds = make_pds(env, firehose)
        out = {}
        for base, own in ((PRIMARY, env.alice.did), (SECOND, env.carol.did)):
            stream = firehose.subscribe(0, base)
            first = await stream.__anext__()
            await _post(pds, own, f"after-{base[-3:]}")
            events = [_repo_of(first), *await _read_until(stream, own)]
            await stream.aclose()
            out[base] = events
        return out

    out = run(scenario())
    primary, second = out[PRIMARY], out[SECOND]
    assert {did for _t, _s, did in primary} == {env.alice.did}
    assert {did for _t, _s, did in second} == {env.carol.did}
    # Caught up by #sync for its own accounts only (the legacy account
    # emitted nothing).
    assert [t for t, _s, _d in primary][:1] == ["#sync"]
    assert [t for t, _s, _d in second][:1] == ["#sync"]


def test_firehose_websocket_uses_the_host(env):
    with env.client.websocket_connect(
        "/xrpc/com.atproto.sync.subscribeRepos?cursor=0", headers={"host": "bridge.example.com"}
    ) as socket:
        for _ in range(3):  # carol's #identity, #account and first #commit
            assert _repo_of(socket.receive_bytes())[2] == env.carol.did
    with env.client.websocket_connect(
        "/xrpc/com.atproto.sync.subscribeRepos?cursor=0", headers={"host": "pds.example.org"}
    ) as socket:
        for _ in range(3):
            assert _repo_of(socket.receive_bytes())[2] == env.alice.did


def test_firehose_without_a_host_gets_everything(env):
    async def scenario():
        stream = env.firehose.subscribe(0)
        events = [_repo_of(await stream.__anext__()) for _ in range(6)]
        await stream.aclose()
        return events

    assert {did for _t, _s, did in run(scenario())} == {env.alice.did, env.carol.did}


def test_relays_are_asked_to_crawl_each_address(env):
    results = run(env.pds.request_crawl())
    assert set(results) == {RELAY, f"{RELAY} (bridge.example.com)"}
    assert sorted(body["hostname"] for _url, body in env.http.posts) == ["bridge.example.com", "pds.example.org"]
    assert all(url == f"{RELAY}/xrpc/com.atproto.sync.requestCrawl" for url, _body in env.http.posts)


def test_without_additional_domains_nothing_changes(tmp_path):
    from tests.test_bridge_settings import make_config as plain_config

    config = plain_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    env = SimpleNamespace(repository=repository, policy=build_handle_domains(config), http=FakeHttp())
    pds = make_pds(env, Firehose(repository))
    alice = run(pds.create_account(ALICE, register=False))
    assert registered_endpoint(alice) == PRIMARY
    assert run(pds.accounts_on_other_endpoint()) == []
    assert set(run(pds.request_crawl())) == {RELAY}


def _published(env, account):
    """As if registered with the PLC directory, which the fixture skips."""
    run(env.repository.mark_plc_registered(account.did))
    return dataclasses.replace(account, plc_registered=True)


def test_accounts_a_relay_never_heard_of_are_announced_again(env):
    from bridge.pds import Write

    _published(env, env.alice)
    _published(env, env.carol)
    profile = {"$type": "app.bsky.actor.profile", "displayName": "Carol"}
    run(env.pds.apply_writes(env.carol.did, [Write("create", "app.bsky.actor.profile", "self", profile)]))
    before = run(env.repository.get_record(env.carol.did, "app.bsky.actor.profile", "self"))
    rev = run(env.repository.get_account(env.carol.did)).rev
    env.http.unknown = {env.carol.did}

    seq = run(env.repository.current_firehose_seq())
    announced = run(env.pds.reannounce_unknown_accounts())
    events = run(env.repository.firehose_events_between(seq, run(env.repository.current_firehose_seq())))
    # The legacy account was never published: it isn't asked about.
    assert announced == [env.carol.did]
    assert [event.kind for event in events] == ["#identity", "#account", "#commit"]
    assert {event.did for event in events} == {env.carol.did}
    after = run(env.repository.get_record(env.carol.did, "app.bsky.actor.profile", "self"))
    assert after.cid == before.cid
    assert run(env.repository.get_account(env.carol.did)).rev != rev
    assert {params["did"] for _url, params in env.http.gets} == {env.alice.did, env.carol.did}


def test_a_relay_that_knows_every_account_changes_nothing(env):
    _published(env, env.alice)
    rev = run(env.repository.get_account(env.alice.did)).rev
    assert run(env.pds.reannounce_unknown_accounts()) == []
    assert run(env.repository.get_account(env.alice.did)).rev == rev


def test_the_first_account_on_an_address_is_announced_once_relays_subscribe(tmp_path, monkeypatch):
    import bridge.pds as pds_module
    from tests.test_bridge_settings import make_config as plain_config

    monkeypatch.setattr(pds_module, "RELAY_RECHECK_DELAY", 0)
    config = plain_config(tmp_path)
    repository = SqliteBridgeRepository(":memory:")
    env = SimpleNamespace(repository=repository, policy=build_handle_domains(config), http=FakeHttp())
    pds = make_pds(env, Firehose(repository))

    async def scenario():
        env.http.unknown = {"*"}
        original = env.http.get

        async def get(url, params=None):
            env.http.unknown = {params["did"]}
            return await original(url, params)

        env.http.get = get
        account = await pds.create_account(ALICE)
        await asyncio.gather(*pds._background)
        return account

    account = run(scenario())
    crawls = [body for url, body in env.http.posts if url.endswith("requestCrawl")]
    assert crawls == [{"hostname": "pds.example.org"}]
    assert [params["did"] for _url, params in env.http.gets] == [account.did]
    assert run(repository.get_account(account.did)).rev != account.rev
