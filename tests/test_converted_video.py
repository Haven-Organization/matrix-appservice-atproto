"""bridge.converted_video: a video Bluesky can't play, converted to MP4 once
and shared by the bridges listed in encrypted_media.bridges, or published as
it is with a notice in its thread.

Run with: python -m pytest tests
"""

from __future__ import annotations

import asyncio
import dataclasses
import itertools
from types import SimpleNamespace

import pytest

import bridge.appservice_routes as routes
from bridge import converted_video, encrypted_media, video_conversion
from bridge.config import EncryptedMediaSection
from bridge.converted_video import maybe_handle_converted_video
from bridge.profile_posts import _build_embed, publish_event_as_posts
from bridge.synapse_client import MediaDownload
from bridge.video_conversion import ANNOUNCE_TYPE, RECORD_KEY, ConvertedVideo

ROOM = "!profile:example.org"
OWNER = "@alice:example.org"
US = "@bluesky:example.org"
AP = "@fediverse:example.org"
NOSTR = "@nostr:example.org"
WEBM = b"\x1aE\xdf\xa3 a webm video"
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42 the converted video"
NOTICE = video_conversion.notice_text("bluesky")


class FakeSynapse:
    def __init__(self) -> None:
        self.events: dict[str, dict] = {}
        self.media: dict[str, bytes] = {}
        self._ids = itertools.count(1)
        self.uploads: list[tuple[str, str]] = []

    def store(self, room_id: str, event_type: str, content: dict, sender: str) -> dict:
        event = {"event_id": f"$e{next(self._ids)}", "type": event_type, "room_id": room_id,
                 "sender": sender, "content": content}
        self.events[event["event_id"]] = event
        return event

    def sent(self, *, sender: str = US, event_type: str = "m.room.message") -> list[dict]:
        return [e for e in self.events.values() if e["sender"] == sender and e["type"] == event_type]

    async def send_message_event(self, room_id, content, *, as_user_id, ts=None, event_type="m.room.message"):
        return self.store(room_id, event_type, content, as_user_id)["event_id"]

    async def get_event(self, room_id, event_id, *, as_user_id):
        return self.events.get(event_id)

    async def get_relations(self, room_id, event_id, rel_type, *, as_user_id, limit=100):
        return [e for e in reversed(list(self.events.values()))
                if ((e["content"].get("m.relates_to") or {}).get("rel_type") == rel_type
                    and e["content"]["m.relates_to"].get("event_id") == event_id)]

    async def upload_media(self, data, content_type, filename, *, as_user_id):
        self.uploads.append((content_type, filename))
        mxc = f"mxc://example.org/upload{next(self._ids)}"
        self.media[mxc] = data
        return mxc

    async def download_media(self, mxc):
        data = self.media.get(mxc)
        return MediaDownload(content=data, content_type="application/octet-stream") if data is not None else None


class FakeRepository:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.records: dict[str, list] = {}
        self.blobs: list = []

    async def get_records_for_event(self, event_id):
        return self.records.get(event_id, [])

    async def get_chat_message_for_event(self, event_id):
        return None

    async def get_value(self, key):
        return self.values.get(key)

    async def set_value(self, key, value):
        self.values[key] = value

    async def add_blob(self, row):
        self.blobs.append(row)

    async def publish_media(self, media):
        pass

    async def forget_media_for_event(self, event_id):
        pass


class FakePds:
    def __init__(self, repository: FakeRepository) -> None:
        self.repository = repository
        self.posts: list[tuple[str, dict]] = []  # (Matrix event, record)
        self._keys = itertools.count(1)

    def next_record_key(self) -> str:
        return f"rkey{next(self._keys)}"

    def hosting_base_url(self, account) -> str:
        return "https://pds.example.org"

    async def apply_writes(self, did, writes):
        for write in writes:
            self.posts.append((write.matrix_event_id, write.record))
            self.repository.records.setdefault(write.matrix_event_id, []).append(write)


ACCOUNT = SimpleNamespace(did="did:plc:alice", matrix_user_id=OWNER)


@pytest.fixture
def bridge(monkeypatch):
    synapse = FakeSynapse()
    repository = FakeRepository()
    config = SimpleNamespace(
        appservice=SimpleNamespace(bot_localpart="bluesky", command_prefix="]", other_bot_users=[]),
        synapse=SimpleNamespace(server_name="example.org"),
        bridge=SimpleNamespace(video_conversion_max_mb=10, additional_domains=()),
        encrypted_media=EncryptedMediaSection(),
    )
    app = SimpleNamespace(state=SimpleNamespace(config=config, synapse=synapse, repository=repository,
                                                pds=FakePds(repository), background_tasks=set()))
    request = SimpleNamespace(app=app)
    conversions: list[bytes] = []

    async def convert(data):
        conversions.append(data)
        return ConvertedVideo(MP4_BYTES, 640, 360, 1500) if bridge_ns.convert_works else None

    async def handle(request, event):
        # The real chain from the announcement hook on, cut down to a
        # Profile Room post by its owner.
        if await maybe_handle_converted_video(request, event):
            return
        if event.get("type") != "m.room.message" or event.get("sender") != OWNER:
            return
        if await repository.get_records_for_event(event["event_id"]):
            return
        await publish_event_as_posts(request, ACCOUNT, event)

    monkeypatch.setattr(video_conversion, "convert_to_mp4", convert)
    monkeypatch.setattr(routes, "_handle_event", handle)
    monkeypatch.setattr("bridge.commands.domain_bots", lambda config: ())
    for state in (converted_video._busy, converted_video._original, converted_video._notice_due,
                  converted_video._waiting, encrypted_media._held):
        state.clear()
    bridge_ns = SimpleNamespace(app=app, synapse=synapse, repository=repository, request=request,
                                conversions=conversions, convert_works=True)
    return bridge_ns


def _listing(bridge, *bridges: str, wait: float = 0) -> None:
    bridge.app.state.config.encrypted_media = EncryptedMediaSection(bridges=bridges, wait_seconds=wait)


def _post(bridge, *, mime="video/webm", data=WEBM, size: int | None = None, filename="clip.webm") -> dict:
    mxc = f"mxc://example.org/{filename}"
    bridge.synapse.media[mxc] = data
    info = {"mimetype": mime, "w": 641, "h": 361}
    if size is not None:
        info["size"] = size
    return bridge.synapse.store(ROOM, "m.room.message",
                                {"msgtype": "m.video", "body": filename, "url": mxc, "info": info}, OWNER)


async def _settle(app) -> None:
    for _ in range(50):
        tasks = list(app.state.background_tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks)


async def _deliver(bridge, event) -> None:
    await routes.handle_event(bridge.request, event)


def _run(bridge, *events) -> None:
    async def main():
        for event in events:
            await _deliver(bridge, event)
        await _settle(bridge.app)
    asyncio.run(main())


def _embeds(bridge, event) -> list[dict]:
    return [record.get("embed") for event_id, record in bridge.app.state.pds.posts if event_id == event["event_id"]]


def _notices(bridge) -> list[dict]:
    return [e for e in bridge.synapse.sent() if e["content"].get("body") == NOTICE]


def _announcements(bridge, sender: str = US) -> list[dict]:
    return [e["content"] for e in bridge.synapse.sent(sender=sender, event_type=ANNOUNCE_TYPE)]


def _is_link_card(embed: dict | None) -> bool:
    return bool(embed) and embed["$type"] == "app.bsky.embed.external"


def test_webm_is_converted_here_announced_and_embedded(bridge) -> None:
    _listing(bridge, US, AP)
    post = _post(bridge)
    _run(bridge, post)
    assert bridge.conversions == [WEBM]
    [(mime, filename)] = bridge.synapse.uploads
    assert mime == "video/mp4" and filename == "clip.mp4"
    [embed] = _embeds(bridge, post)
    assert embed["$type"] == "app.bsky.embed.video" and embed["video"]["size"] == len(MP4_BYTES)
    assert embed["aspectRatio"] == {"width": 640, "height": 360}
    mp4 = bridge.repository.values[RECORD_KEY.format(post["content"]["url"])]
    assert [row for row in bridge.repository.blobs if mp4 in dataclasses.astuple(row)]
    in_progress, done = _announcements(bridge)
    relation = {"rel_type": ANNOUNCE_TYPE, "event_id": post["event_id"]}
    assert in_progress == {"m.relates_to": relation, "source_url": post["content"]["url"]}
    assert done == {"m.relates_to": relation, "source_url": post["content"]["url"], "url": mp4,
                    "info": {"mimetype": "video/mp4", "size": len(MP4_BYTES), "w": 640, "h": 360, "duration": 1500}}
    assert not _notices(bridge)


def test_alone_it_converts_without_an_in_progress_announcement(bridge) -> None:
    post = _post(bridge)
    _run(bridge, post)
    [done] = _announcements(bridge)
    assert done["url"] and "failed" not in done
    assert _embeds(bridge, post)[0]["$type"] == "app.bsky.embed.video"


def test_a_known_copy_is_used(bridge) -> None:
    post = _post(bridge)
    bridge.synapse.media["mxc://example.org/known.mp4"] = MP4_BYTES
    bridge.repository.values[RECORD_KEY.format(post["content"]["url"])] = "mxc://example.org/known.mp4"
    _run(bridge, post)
    assert bridge.conversions == [] and bridge.synapse.uploads == [] and _announcements(bridge) == []
    [embed] = _embeds(bridge, post)
    assert embed["$type"] == "app.bsky.embed.video"
    assert embed["aspectRatio"] == {"width": 641, "height": 361}  # the original's, with no info kept
    assert not _notices(bridge)


def test_a_siblings_finished_copy_is_used(bridge) -> None:
    _listing(bridge, AP, US)
    post = _post(bridge)
    bridge.synapse.media["mxc://example.org/ap.mp4"] = MP4_BYTES
    bridge.synapse.store(ROOM, ANNOUNCE_TYPE, {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post["event_id"]},
        "source_url": post["content"]["url"], "url": "mxc://example.org/ap.mp4",
        "info": {"mimetype": "video/mp4", "size": len(MP4_BYTES), "w": 320, "h": 180},
    }, AP)
    _run(bridge, post)
    assert bridge.conversions == [] and _announcements(bridge) == []
    [embed] = _embeds(bridge, post)
    assert embed["$type"] == "app.bsky.embed.video" and embed["aspectRatio"] == {"width": 320, "height": 180}


def test_a_siblings_in_progress_then_done_announcement(bridge) -> None:
    _listing(bridge, AP, US)
    post = _post(bridge)
    relation = {"rel_type": ANNOUNCE_TYPE, "event_id": post["event_id"]}
    bridge.synapse.store(ROOM, ANNOUNCE_TYPE, {"m.relates_to": relation, "source_url": post["content"]["url"]}, AP)
    bridge.synapse.media["mxc://example.org/ap.mp4"] = MP4_BYTES

    async def main():
        await _deliver(bridge, post)
        for _ in range(5):
            await asyncio.sleep(0)
        assert _embeds(bridge, post) == []  # waiting on the other bridge
        done = bridge.synapse.store(ROOM, ANNOUNCE_TYPE, {
            "m.relates_to": relation, "source_url": post["content"]["url"], "url": "mxc://example.org/ap.mp4",
            "info": {"mimetype": "video/mp4", "size": len(MP4_BYTES), "w": 320, "h": 180},
        }, AP)
        await _deliver(bridge, done)
        await _settle(bridge.app)

    asyncio.run(main())
    assert bridge.conversions == [] and _announcements(bridge) == []
    [embed] = _embeds(bridge, post)
    assert embed["$type"] == "app.bsky.embed.video"
    assert bridge.repository.values[RECORD_KEY.format(post["content"]["url"])] == "mxc://example.org/ap.mp4"
    assert not _notices(bridge)


def test_a_siblings_failed_announcement_means_link_card_and_notice(bridge) -> None:
    _listing(bridge, AP, US)
    post = _post(bridge)
    bridge.synapse.store(ROOM, ANNOUNCE_TYPE, {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post["event_id"]},
        "source_url": post["content"]["url"], "failed": True,
    }, AP)
    _run(bridge, post)
    assert bridge.conversions == []
    [embed] = _embeds(bridge, post)
    assert _is_link_card(embed)
    [notice] = _notices(bridge)
    assert notice["content"]["msgtype"] == "m.notice"
    assert notice["content"]["m.relates_to"] == {"rel_type": "m.thread", "event_id": post["event_id"],
                                                 "is_falling_back": True,
                                                 "m.in_reply_to": {"event_id": post["event_id"]}}


def test_failed_conversion_is_announced_and_published_as_it_is(bridge) -> None:
    _listing(bridge, US, AP)
    bridge.convert_works = False
    post = _post(bridge)
    _run(bridge, post)
    assert _announcements(bridge)[-1] == {
        "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": post["event_id"]},
        "source_url": post["content"]["url"], "failed": True,
    }
    assert _is_link_card(_embeds(bridge, post)[0]) and len(_notices(bridge)) == 1


def test_over_the_limit_is_a_link_card_and_notice(bridge) -> None:
    post = _post(bridge, size=11 * 1024 * 1024)
    _run(bridge, post)
    assert bridge.conversions == [] and _announcements(bridge) == []
    assert _is_link_card(_embeds(bridge, post)[0]) and len(_notices(bridge)) == 1


@pytest.mark.parametrize("setting", [0, None, ""])
def test_setting_off_is_a_link_card_and_notice(bridge, setting) -> None:
    bridge.app.state.config.bridge.video_conversion_max_mb = setting
    post = _post(bridge)
    _run(bridge, post)
    assert bridge.conversions == []
    assert _is_link_card(_embeds(bridge, post)[0]) and len(_notices(bridge)) == 1


def test_mp4_is_untouched(bridge) -> None:
    post = _post(bridge, mime="video/mp4", data=MP4_BYTES, filename="clip.mp4")
    _run(bridge, post)
    assert bridge.conversions == [] and _announcements(bridge) == [] and not _notices(bridge)
    [embed] = _embeds(bridge, post)
    assert embed["$type"] == "app.bsky.embed.video" and embed["aspectRatio"] == {"width": 641, "height": 361}


def test_no_second_notice_on_replays_or_redelivery(bridge) -> None:
    bridge.app.state.config.bridge.video_conversion_max_mb = 0
    post = _post(bridge)
    _run(bridge, post)
    bridge.repository.records.clear()  # as if published anew (a replay that got through)
    _run(bridge, post, post)
    assert len(_notices(bridge)) == 1


def test_a_duplicate_delivery_while_converting_converts_once(bridge) -> None:
    _listing(bridge, US, AP)
    post = _post(bridge)
    _run(bridge, post, post)
    assert len(bridge.conversions) == 1 and len(_embeds(bridge, post)) == 1


def test_edits_never_convert_or_notice(bridge) -> None:
    post = _post(bridge)
    edit = bridge.synapse.store(ROOM, "m.room.message", {
        "msgtype": "m.video", "body": "* clip.webm", "url": post["content"]["url"],
        "m.new_content": dict(post["content"]),
        "m.relates_to": {"rel_type": "m.replace", "event_id": post["event_id"]},
    }, OWNER)
    synthetic = dict(edit, content=dict(post["content"]))

    async def build():
        token = encrypted_media.handling(edit)
        try:
            return await _build_embed(bridge.request, ACCOUNT, synthetic)
        finally:
            encrypted_media.done_handling(token)

    async def main():
        embed = await build()
        await _settle(bridge.app)
        return embed

    assert _is_link_card(asyncio.run(main()))
    assert bridge.conversions == [] and not _notices(bridge) and not converted_video._notice_due
    # With a known copy, an edit uses it.
    bridge.synapse.media["mxc://example.org/known.mp4"] = MP4_BYTES
    bridge.repository.values[RECORD_KEY.format(post["content"]["url"])] = "mxc://example.org/known.mp4"
    assert asyncio.run(main())["$type"] == "app.bsky.embed.video"
    assert bridge.conversions == [] and not _notices(bridge)


def test_unlisted_or_own_announcements_are_ignored(bridge) -> None:
    _listing(bridge, AP, US)
    for sender in (NOSTR, US):
        event = bridge.synapse.store(ROOM, ANNOUNCE_TYPE, {
            "m.relates_to": {"rel_type": ANNOUNCE_TYPE, "event_id": "$post"},
            "source_url": "mxc://example.org/src", "url": "mxc://example.org/mp4",
        }, sender)
        _run(bridge, event)
    assert RECORD_KEY.format("mxc://example.org/src") not in bridge.repository.values


def test_config(tmp_path) -> None:
    from bridge.config import ConfigError, load_config

    base = (
        "synapse: {base_url: http://127.0.0.1:8008, server_name: example.org}\n"
        "appservice: {id: x, hs_token: a, as_token: b, bot_localpart: bluesky, registration_path: ./r.yaml}\n"
    )
    path = tmp_path / "config.yaml"

    def load(extra: str = ""):
        path.write_text(base + "bridge: {domain: example.org, public_base_url: https://pds.example.org" + extra + "}\n")
        return load_config(path).bridge.video_conversion_max_mb

    assert load() == 10
    assert load(", video_conversion_max_mb: 25") == 25
    assert load(", video_conversion_max_mb: 0") == 0
    assert load(", video_conversion_max_mb: null") == 0
    assert load(", video_conversion_max_mb: ''") == 0
    with pytest.raises(ConfigError):
        load(", video_conversion_max_mb: -1")
