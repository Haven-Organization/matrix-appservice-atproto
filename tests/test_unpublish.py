"""]unpublish: make the network drop a post that is already gone from this
server, by writing an ordinary delete for it while relays are listening."""

from __future__ import annotations

from types import SimpleNamespace

from bridge import commands
from bridge.matrix_records import POST_COLLECTION
from bridge.pds import Write
from tests import test_identities
from tests.test_identities import ADMIN, ALICE, run

env = test_identities.env

RKEY = "3n4zzhqnvwlul"


def _setup(env, monkeypatch):
    env.say(ALICE, "]create profile")
    [account] = run(env.repository.list_accounts_for_user(ALICE))
    handle = env.app.state.pds.handle_of(account)
    env.app.state.http_client = None

    async def resolve(_http, reference, **_kwargs):
        if reference in (account.did, handle):
            return SimpleNamespace(did=account.did, handle=handle)
        return SimpleNamespace(did="did:plc:elsewhere", handle="someone.example.com")

    monkeypatch.setattr(commands, "resolve_account", resolve)
    commits = []
    firehose = env.app.state.pds._firehose
    original = firehose.emit_commit

    async def record(**kwargs):
        commits.append([(op["action"], op["path"]) for op in kwargs["ops"]])
        return await original(**kwargs)

    monkeypatch.setattr(firehose, "emit_commit", record)
    return account, handle, commits


def test_a_post_already_gone_gets_a_delete_relays_see(env, monkeypatch):
    account, handle, commits = _setup(env, monkeypatch)
    link = f"https://bsky.app/profile/{handle}/post/{RKEY}"
    reply = env.say(ADMIN, f"]unpublish {link}")
    assert "Sent Bluesky a delete" in reply
    path = f"{POST_COLLECTION}/{RKEY}"
    assert commits[-2:] == [[("create", path)], [("delete", path)]]
    # Nothing is left behind.
    assert run(env.app.state.pds.get_record(account.did, POST_COLLECTION, RKEY)) is None


def test_a_post_still_here_is_left_to_its_matrix_message(env, monkeypatch):
    account, handle, commits = _setup(env, monkeypatch)
    record = {"$type": POST_COLLECTION, "text": "hi", "createdAt": "2026-12-25T00:00:00Z"}
    run(env.app.state.pds.apply_writes(account.did, [Write("create", POST_COLLECTION, RKEY, record)]))
    before = len(commits)
    reply = env.say(ADMIN, f"]unpublish at://{account.did}/{POST_COLLECTION}/{RKEY}")
    assert "still here" in reply and len(commits) == before
    assert run(env.app.state.pds.get_record(account.did, POST_COLLECTION, RKEY)) is not None


def test_only_admins_and_only_local_posts(env, monkeypatch):
    account, handle, commits = _setup(env, monkeypatch)
    link = f"https://bsky.app/profile/{handle}/post/{RKEY}"
    assert "Only a server admin" in env.say(ALICE, f"]unpublish {link}")
    assert "isn't from an account on this server" in env.say(
        ADMIN, f"]unpublish https://bsky.app/profile/someone.example.com/post/{RKEY}")
    assert "Usage:" in env.say(ADMIN, "]unpublish")
    assert not commits or all(ops[0][0] != "delete" for ops in commits)
