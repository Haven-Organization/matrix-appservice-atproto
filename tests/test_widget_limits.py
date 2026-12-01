"""How much one user may make the widget fetch (bridge.widget_limits)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException

from bridge import widget_limits


def _request(path="/widget/api/browse/feed", amount=3, app=None):
    app = app or SimpleNamespace(state=SimpleNamespace(
        config=SimpleNamespace(bridge=SimpleNamespace(widget_requests_per_minute=amount))))
    return SimpleNamespace(app=app, url=SimpleNamespace(path=path))


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=1000.0)
    monkeypatch.setattr(widget_limits, "time", SimpleNamespace(monotonic=lambda: now.at))
    return now


def _spend(request, user, times):
    for _ in range(times):
        widget_limits.limit(request, user)


def test_each_user_has_a_minutes_worth(clock) -> None:
    request = _request()
    _spend(request, "@a:example.org", 3)
    with pytest.raises(HTTPException) as refused:
        widget_limits.limit(request, "@a:example.org")
    assert refused.value.status_code == 429
    _spend(request, "@b:example.org", 3)
    clock.at += 20
    _spend(request, "@a:example.org", 1)
    with pytest.raises(HTTPException):
        widget_limits.limit(request, "@a:example.org")


def test_settings_are_not_counted_and_zero_is_no_limit(clock) -> None:
    _spend(_request("/widget/api/context"), "@a:example.org", 50)
    _spend(_request("/widget/api/following"), "@a:example.org", 50)
    _spend(_request(amount=0), "@a:example.org", 50)


def test_a_request_is_never_dearer_than_a_minute(clock) -> None:
    request = _request()
    widget_limits.charge(request, "@a:example.org", 99)
    with pytest.raises(HTTPException):
        widget_limits.charge(request, "@a:example.org")


def test_sign_ins_have_a_limit_of_their_own(clock) -> None:
    request = _request("/widget/api/browse/login/password", amount=0)
    _spend(request, "@a:example.org", 10)
    with pytest.raises(HTTPException):
        widget_limits.limit(request, "@a:example.org")


def test_fetched_once_for_everyone(clock) -> None:
    async def scenario():
        cache = widget_limits.SharedCache(30)
        calls = []

        async def fetch():
            calls.append(1)
            await asyncio.sleep(0.01)
            return {"posts": [len(calls)]}

        first, second = await asyncio.gather(cache.get("k", fetch), cache.get("k", fetch))
        first["posts"].append("changed")
        assert second == await cache.get("k", fetch) == {"posts": [1]} and len(calls) == 1
        clock.at += 31
        assert await cache.get("k", fetch) == {"posts": [2]}

    asyncio.run(scenario())


def test_failures_and_empty_answers_are_not_kept(clock) -> None:
    async def scenario():
        cache = widget_limits.SharedCache(30)
        answers = [None, ValueError("no"), "yes"]

        async def fetch():
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        assert await cache.get("k", fetch) is None
        with pytest.raises(ValueError):
            await cache.get("k", fetch)
        assert await cache.get("k", fetch) == "yes" == await cache.get("k", fetch)

    asyncio.run(scenario())


def test_one_viewer_leaving_does_not_stop_the_others(clock) -> None:
    async def scenario():
        cache = widget_limits.SharedCache(30)

        async def fetch():
            await asyncio.sleep(0.02)
            return "done"

        leaving = asyncio.ensure_future(cache.get("k", fetch))
        staying = asyncio.ensure_future(cache.get("k", fetch))
        await asyncio.sleep(0)
        leaving.cancel()
        assert await staying == "done"

    asyncio.run(scenario())


def test_old_entries_make_room(clock) -> None:
    async def scenario():
        cache = widget_limits.SharedCache(30, entries=2)
        for key in "abc":
            async def fetch(key=key):
                return key

            await cache.get(key, fetch)
        assert list(cache._kept) == ["b", "c"]

    asyncio.run(scenario())


def test_an_app_keeps_its_caches() -> None:
    request = SimpleNamespace(app=FastAPI())
    cache = widget_limits.shared_cache(request, "feeds", 30)
    assert widget_limits.shared_cache(request, "feeds", 30) is cache
    assert widget_limits.shared_cache(request, "others", 30) is not cache
