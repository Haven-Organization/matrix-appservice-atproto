"""The widget's Home page: reading Bluesky from inside Matrix, and
importing what you find.

Almost everything is read from Bluesky's public AppView, which needs no
login: feeds (Discover and any feed generator), profiles, an account's
posts, threads and account search. The two things it won't serve without
a login, the Following timeline and post search, are asked of the
configured AppView (``atproto.appview_url``) on the user's behalf, with a
service-auth token signed by their own account's key, exactly as
``bridge.notification_poller`` asks it for notifications. A feed generator
that won't answer anonymously is retried the same way.

Nothing fetched here is stored. Every post shown is checked against what
is already mirrored, so the page can offer "View on Matrix" instead of
Import for it.
"""

from __future__ import annotations

import html
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from bridge.atproto import cbor
from bridge.atproto.identity import fetch_public, parse_account_reference, post_url, resolve_handle
from bridge.atproto.keys import SigningKey
from bridge.atproto.service_auth import service_auth_token
from bridge.commands import _block_rkey
from bridge.post_lookup import locate_post_by_uri
from bridge.post_mirroring import render_text
from bridge.repository import Account
from bridge.widget import _session_user
from bridge.widget_limits import shared_cache

logger = logging.getLogger(__name__)

router = APIRouter()

PUBLIC_APPVIEW = "https://public.api.bsky.app"
DISCOVER_FEED = "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot"
_PAGE_SIZE = 30
# How long a public answer is shown to others who ask for the same.
_PUBLIC_SECONDS = 30.0
# The most posts looked up in Matrix at once.
_MAX_KNOWN = 200
_NO_STORE = {"Cache-Control": "no-store"}

_DID_RE = re.compile(r"^did:(plc:[a-z2-7]{24}|web:[A-Za-z0-9.%-]+)$")
_RKEY = r"[A-Za-z0-9._:~-]+"
_FEED_URL_RE = re.compile(rf"^https?://(?:www\.)?bsky\.app/profile/([^/?#]+)/feed/({_RKEY})/?(?:[?#].*)?$")
_FEED_URI_RE = re.compile(rf"^at://([^/]+)/app\.bsky\.feed\.generator/({_RKEY})$")
_POST_URL_RE = re.compile(rf"^https?://(?:www\.)?bsky\.app/profile/([^/?#]+)/post/({_RKEY})/?(?:[?#].*)?$")
_POST_URI_RE = re.compile(rf"^at://([^/]+)/app\.bsky\.feed\.post/({_RKEY})$")

# Suggested feed generators change slowly; ask the AppView once an hour.
_SUGGESTED_TTL = 3600.0
_suggested_cache: dict[str, Any] = {"at": 0.0, "feeds": []}


# -- asking the AppView ---------------------------------------------------------------


async def public_get(request: Request, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """``method`` on the public AppView; ``None`` if it didn't answer 200.
    Everyone sees the same, so it is fetched once for all of them, except
    for profiles, which people look at to see their own change."""
    async def ask() -> dict[str, Any] | None:
        response = await fetch_public(
            request.app.state.http_client, f"{PUBLIC_APPVIEW}/xrpc/{method}", params=params, max_bytes=5_000_000
        )
        return response.json() if response is not None else None

    if method == "app.bsky.actor.getProfile":
        return await ask()
    return await shared_cache(request, "appview", _PUBLIC_SECONDS).get((method, *sorted(params.items())), ask)


def _can_sign(account: Account | None) -> bool:
    return account is not None and account.plc_registered and account.active


async def authed_get(request: Request, account: Account, method: str, params: dict[str, Any]) -> dict[str, Any] | None:
    """``method`` on the configured AppView, as ``account``; ``None`` if it
    didn't answer 200."""
    config = request.app.state.config
    token = service_auth_token(
        SigningKey.from_hex(account.signing_key_hex),
        issuer=account.did,
        audience=config.atproto.appview_did,
        method=method,
    )
    try:
        response = await request.app.state.service_client.get(
            f"{config.atproto.appview_url}/xrpc/{method}", params=params, headers={"Authorization": f"Bearer {token}"}
        )
    except Exception as exc:  # network trouble
        logger.info("%s for %s failed: %r", method, account.did, exc)
        return None
    if response.status_code != 200:
        logger.info("%s for %s: HTTP %d %s", method, account.did, response.status_code, response.text[:120])
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def _own_account(request: Request, user: str) -> Account | None:
    return await request.app.state.repository.get_account_for_user(user)


# -- references the user pastes ---------------------------------------------------------


async def _did_for(request: Request, actor: str) -> str | None:
    """A DID for a handle or DID."""
    if _DID_RE.match(actor):
        return actor
    reference = parse_account_reference(actor)
    if reference is None:
        return None
    if reference.startswith("did:"):
        return reference
    return await resolve_handle(request.app.state.http_client, reference)


async def resolve_feed_reference(request: Request, text: str) -> str | None:
    """The at:// URI of the feed generator a bsky.app feed link or at://
    URI names, with a handle resolved to its DID; ``None`` if it isn't one."""
    text = (text or "").strip()
    match = _FEED_URL_RE.match(text) or _FEED_URI_RE.match(text)
    if match is None:
        return None
    did = await _did_for(request, match.group(1))
    if did is None:
        return None
    return f"at://{did}/app.bsky.feed.generator/{match.group(2)}"


async def resolve_post_reference(request: Request, text: str) -> str | None:
    """The at:// URI of the post a bsky.app post link or at:// URI names."""
    text = (text or "").strip()
    match = _POST_URL_RE.match(text) or _POST_URI_RE.match(text)
    if match is None:
        return None
    did = await _did_for(request, match.group(1))
    if did is None:
        return None
    return f"at://{did}/app.bsky.feed.post/{match.group(2)}"


# -- turning AppView views into what the page shows ---------------------------------------


def _author(view: Any) -> dict[str, Any]:
    view = view if isinstance(view, dict) else {}
    handle = str(view.get("handle") or "")
    return {
        "did": str(view.get("did") or ""),
        "handle": handle,
        "display_name": str(view.get("displayName") or "") or handle,
        "avatar_url": view.get("avatar") if isinstance(view.get("avatar"), str) else None,
    }


def _rkey(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def _text_html(text: str, facets: Any) -> str:
    return render_text(text, facets).replace("\n", "<br>")


def _media(embed: Any, url: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None]:
    """(media items, link card, quoted record view) from a post's embed view."""
    media: list[dict[str, Any]] = []
    external = None
    quoted = None
    if not isinstance(embed, dict):
        return media, external, quoted
    kind = str(embed.get("$type") or "")
    if kind.startswith("app.bsky.embed.recordWithMedia"):
        inner_media, external, _ = _media(embed.get("media"), url)
        media.extend(inner_media)
        record = embed.get("record")
        quoted = record.get("record") if isinstance(record, dict) else None
    elif kind.startswith("app.bsky.embed.images"):
        for image in embed.get("images") or []:
            if isinstance(image, dict) and isinstance(image.get("thumb"), str):
                media.append({
                    "type": "image", "url": image["thumb"], "full_url": image.get("fullsize") or image["thumb"],
                    "description": str(image.get("alt") or ""),
                })
    elif kind.startswith("app.bsky.embed.video"):
        # An HLS stream, which the page plays with hls.js.
        playlist, thumbnail = embed.get("playlist"), embed.get("thumbnail")
        if isinstance(playlist, str) and playlist.startswith("https://"):
            ratio = embed.get("aspectRatio") if isinstance(embed.get("aspectRatio"), dict) else {}
            width, height = ratio.get("width"), ratio.get("height")
            sized = all(type(n) is int and n > 0 for n in (width, height))
            media.append({
                "type": "video", "url": playlist, "full_url": url, "description": str(embed.get("alt") or "Video"),
                "poster": thumbnail if isinstance(thumbnail, str) else None,
                "aspect": f"{width} / {height}" if sized else None,
            })
    elif kind.startswith("app.bsky.embed.external"):
        card = embed.get("external")
        if isinstance(card, dict) and isinstance(card.get("uri"), str) and card["uri"].startswith(("https://", "http://")):
            external = {
                "uri": card["uri"], "title": str(card.get("title") or ""), "description": str(card.get("description") or ""),
                "thumb": card.get("thumb") if isinstance(card.get("thumb"), str) else None,
            }
    elif kind.startswith("app.bsky.embed.record"):
        quoted = embed.get("record")
    return media, external, quoted


def _quote(view: Any) -> dict[str, Any] | None:
    """A quoted post, from an ``embed.record#viewRecord``."""
    if not isinstance(view, dict) or not str(view.get("$type") or "").endswith("#viewRecord"):
        return None
    uri = str(view.get("uri") or "")
    if "/app.bsky.feed.post/" not in uri:
        return None
    value = view.get("value") if isinstance(view.get("value"), dict) else {}
    author = _author(view.get("author"))
    return {
        "uri": uri,
        "url": post_url(author["did"] or uri.split("/")[2], _rkey(uri)),
        "author": author,
        "content_html": _text_html(str(value.get("text") or ""), value.get("facets")),
        "created_at": value.get("createdAt") or view.get("indexedAt"),
    }


async def normalize_post(
    request: Request, view: Any, *, reason: Any = None, reply: Any = None
) -> dict[str, Any] | None:
    """What the page needs of one ``postView``, plus whether (and where)
    it is already in Matrix."""
    if not isinstance(view, dict) or not isinstance(view.get("uri"), str):
        return None
    uri = view["uri"]
    record = view.get("record") if isinstance(view.get("record"), dict) else {}
    author = _author(view.get("author"))
    url = post_url(author["did"] or uri.split("/")[2], _rkey(uri))
    media, external, quoted = _media(view.get("embed"), url)
    post: dict[str, Any] = {
        "uri": uri,
        "cid": str(view.get("cid") or ""),
        "url": url,
        "author": author,
        "created_at": record.get("createdAt") or view.get("indexedAt"),
        "content_html": _text_html(str(record.get("text") or ""), record.get("facets")),
        "media": media,
        "external": external,
        "quote": _quote(quoted),
        "counts": {
            "replies": int(view.get("replyCount") or 0),
            "reposts": int(view.get("repostCount") or 0) + int(view.get("quoteCount") or 0),
            "likes": int(view.get("likeCount") or 0),
        },
        "in_reply_to": None,
        "reply_hint_handle": None,
        "reply_hint_display_name": None,
        "reposted_by": None,
        "already_imported": False,
        "matrix_room_id": None,
        "matrix_event_id": None,
    }
    parent = (record.get("reply") or {}).get("parent") if isinstance(record.get("reply"), dict) else None
    if isinstance(parent, dict) and isinstance(parent.get("uri"), str):
        post["in_reply_to"] = parent["uri"]
        if isinstance(reply, dict) and isinstance(reply.get("parent"), dict):
            hint = _author(reply["parent"].get("author"))
            post["reply_hint_handle"] = hint["handle"] or None
            post["reply_hint_display_name"] = hint["display_name"] or None
    if isinstance(reason, dict) and str(reason.get("$type") or "").endswith("#reasonRepost"):
        post["reposted_by"] = _author(reason.get("by"))
    found = await locate_post_by_uri(request.app, uri)
    if found is not None:
        post.update(already_imported=True, matrix_room_id=found.room_id, matrix_event_id=found.event_id)
    return post


async def _feed_posts(request: Request, items: Any) -> list[dict[str, Any]]:
    """Posts from a list of ``feedViewPost``."""
    posts = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        post = await normalize_post(request, item.get("post"), reason=item.get("reason"), reply=item.get("reply"))
        if post is not None:
            posts.append(post)
    return posts


def _feed_generator(view: Any) -> dict[str, Any] | None:
    if not isinstance(view, dict) or not isinstance(view.get("uri"), str):
        return None
    creator = _author(view.get("creator"))
    return {
        "uri": view["uri"],
        "display_name": str(view.get("displayName") or _rkey(view["uri"])),
        "description": str(view.get("description") or ""),
        "avatar_url": view.get("avatar") if isinstance(view.get("avatar"), str) else None,
        "creator_handle": creator["handle"],
    }


# -- routes ------------------------------------------------------------------------------


@router.get("/widget/api/browse/feeds")
async def browse_feeds(request: Request) -> JSONResponse:
    """The feed picker's choices: the built-in Following (needs a Bluesky
    identity here) and Discover, then suggested and popular feeds."""
    user = _session_user(request)
    own = await _own_account(request, user)
    now = time.monotonic()
    if now - _suggested_cache["at"] > _SUGGESTED_TTL or not _suggested_cache["feeds"]:
        feeds: list[dict[str, Any]] = []
        for method in ("app.bsky.feed.getSuggestedFeeds", "app.bsky.unspecced.getPopularFeedGenerators"):
            data = await public_get(request, method, {"limit": 15})
            for view in (data or {}).get("feeds") or []:
                generator = _feed_generator(view)
                if generator and generator["uri"] != DISCOVER_FEED and all(f["uri"] != generator["uri"] for f in feeds):
                    feeds.append(generator)
        if feeds:
            _suggested_cache.update(at=now, feeds=feeds)
    return JSONResponse(
        {
            "builtin": [
                {"id": "following", "label": "Following", "available": _can_sign(own)},
                {"id": "discover", "label": "Discover", "available": True},
            ],
            "suggested": _suggested_cache["feeds"],
        },
        headers=_NO_STORE,
    )


@router.get("/widget/api/browse/feed_info")
async def browse_feed_info(request: Request, feed: str) -> JSONResponse:
    """Check a feed link or at:// URI the user wants to add to their
    picker: resolve it and ask the AppView what it is."""
    _session_user(request)
    uri = await resolve_feed_reference(request, feed)
    if uri is None:
        raise HTTPException(400, "That isn't a Bluesky feed link (https://bsky.app/profile/<handle>/feed/<name>).")
    data = await public_get(request, "app.bsky.feed.getFeedGenerator", {"feed": uri})
    generator = _feed_generator((data or {}).get("view"))
    if generator is None:
        raise HTTPException(404, "Couldn't find that feed.")
    generator["is_online"] = bool((data or {}).get("isOnline", True))
    return JSONResponse(generator, headers=_NO_STORE)


@router.get("/widget/api/browse/timeline")
async def browse_timeline(request: Request, feed: str = "discover", cursor: str = "") -> JSONResponse:
    """One page of a feed: "following", "discover", or a feed generator's
    at:// URI (or bsky.app link)."""
    user = _session_user(request)
    own = await _own_account(request, user)
    params: dict[str, Any] = {"limit": _PAGE_SIZE}
    if cursor:
        params["cursor"] = cursor
    if feed == "following":
        if not _can_sign(own):
            return JSONResponse({"posts": [], "cursor": None, "needs_profile": True}, headers=_NO_STORE)
        data = await authed_get(request, own, "app.bsky.feed.getTimeline", params)
    else:
        uri = DISCOVER_FEED if feed == "discover" else await resolve_feed_reference(request, feed)
        if uri is None:
            raise HTTPException(400, "Unknown feed.")
        params["feed"] = uri
        data = await public_get(request, "app.bsky.feed.getFeed", params)
        if data is None and _can_sign(own):
            # Some feeds only answer a signed-in viewer.
            data = await authed_get(request, own, "app.bsky.feed.getFeed", params)
    if data is None:
        raise HTTPException(502, "Bluesky didn't answer, try again in a moment.")
    return JSONResponse(
        {"posts": await _feed_posts(request, data.get("feed")), "cursor": data.get("cursor") or None, "needs_profile": False},
        headers=_NO_STORE,
    )


@router.get("/widget/api/browse/search")
async def browse_search(request: Request, q: str, cursor: str = "", accounts_too: bool = True) -> JSONResponse:
    """Accounts matching ``q`` (public), and posts matching it (asked as
    the user, so only with a Bluesky identity here). ``accounts_too``: not
    for a page that found the accounts itself."""
    user = _session_user(request)
    q = q.strip()
    if not q:
        raise HTTPException(400, "Type something to search for.")
    own = await _own_account(request, user)
    accounts: list[dict[str, Any]] = []
    if not cursor and accounts_too:
        data = await public_get(request, "app.bsky.actor.searchActors", {"q": q, "limit": 8})
        accounts = [_author(view) for view in (data or {}).get("actors") or [] if isinstance(view, dict)]
    posts: list[dict[str, Any]] = []
    next_cursor = None
    if _can_sign(own):
        params: dict[str, Any] = {"q": q, "limit": 25, "sort": "latest"}
        if cursor:
            params["cursor"] = cursor
        data = await authed_get(request, own, "app.bsky.feed.searchPosts", params)
        for view in (data or {}).get("posts") or []:
            post = await normalize_post(request, view)
            if post is not None:
                posts.append(post)
        next_cursor = (data or {}).get("cursor") or None
    return JSONResponse(
        {"accounts": accounts, "posts": posts, "cursor": next_cursor, "posts_need_profile": not _can_sign(own)},
        headers=_NO_STORE,
    )


def _thread_node_ok(node: Any) -> bool:
    return isinstance(node, dict) and str(node.get("$type") or "").endswith("#threadViewPost")


@router.get("/widget/api/browse/thread")
async def browse_thread(request: Request, uri: str) -> JSONResponse:
    """A post with its ancestors up to the root and its direct replies
    (each with the post author's own follow-up, if any)."""
    _session_user(request)
    at_uri = await resolve_post_reference(request, uri)
    if at_uri is None:
        raise HTTPException(400, "That isn't a Bluesky post link.")
    data = await public_get(request, "app.bsky.feed.getPostThread", {"uri": at_uri, "depth": 2, "parentHeight": 40})
    thread = (data or {}).get("thread")
    if not _thread_node_ok(thread):
        raise HTTPException(404, "Couldn't load that post. It may have been deleted, or its author limits who can see it.")
    ancestors: list[dict[str, Any]] = []
    parent = thread.get("parent")
    while _thread_node_ok(parent):
        post = await normalize_post(request, parent.get("post"))
        if post is not None:
            ancestors.insert(0, post)
        parent = parent.get("parent")
    focus = await normalize_post(request, thread.get("post"))
    author_did = (focus or {}).get("author", {}).get("did")
    replies = []
    for node in thread.get("replies") or []:
        if not _thread_node_ok(node):
            continue
        reply = await normalize_post(request, node.get("post"))
        if reply is None:
            continue
        follow_up = next(
            (child for child in node.get("replies") or []
             if _thread_node_ok(child) and (child.get("post") or {}).get("author", {}).get("did") == author_did),
            None,
        )
        reply["op_reply"] = await normalize_post(request, follow_up.get("post")) if follow_up else None
        replies.append(reply)
    return JSONResponse({"ancestors": ancestors, "post": focus, "replies": replies}, headers=_NO_STORE)


def _bio_html(text: str) -> str:
    """A profile's description, with its links made clickable."""
    escape = html.escape
    out = []
    for part in re.split(r"(https?://[^\s<>\"]+)", text):
        if part.startswith(("https://", "http://")):
            out.append(f'<a href="{escape(part, quote=True)}" target="_blank" rel="noopener">{escape(part)}</a>')
        else:
            out.append(escape(part))
    return "".join(out).replace("\n", "<br>")


async def _relation(request: Request, did: str, own: Account | None) -> dict[str, Any]:
    """How the account ``did`` relates to this server and to the user."""
    repository = request.app.state.repository
    local = await repository.get_account(did)
    remote = await repository.get_remote_account(did)
    return {
        "is_local": local is not None,
        "is_self": own is not None and own.did == did,
        "is_following": own is not None and await repository.get_follow_rkey(own.did, did) is not None,
        "is_blocked": own is not None and await _block_rkey(request, own, did) is not None,
        "room_id": local.profile_room_id if local is not None else (remote.room_id if remote is not None else None),
    }


async def profile_view(request: Request, actor: str, own: Account | None) -> dict[str, Any]:
    """A profile as the page shows it; raises 404 if it can't be read."""
    data = await public_get(request, "app.bsky.actor.getProfile", {"actor": actor})
    if not data or not isinstance(data.get("did"), str):
        raise HTTPException(404, "Couldn't find that account.")
    author = _author(data)
    return {
        **author,
        "bio_html": _bio_html(str(data.get("description") or "")),
        "banner_url": data.get("banner") if isinstance(data.get("banner"), str) else None,
        "followers_count": int(data.get("followersCount") or 0),
        "follows_count": int(data.get("followsCount") or 0),
        "posts_count": int(data.get("postsCount") or 0),
        "url": f"https://bsky.app/profile/{author['handle'] or data['did']}",
        **await _relation(request, data["did"], own),
    }


# What the page can't know of what it loads from Bluesky itself
# (widget_direct.js).


@router.get("/widget/api/known/account")
async def known_account(request: Request, did: str) -> JSONResponse:
    user = _session_user(request)
    if not _DID_RE.match(did):
        raise HTTPException(400, "That isn't a DID.")
    return JSONResponse(await _relation(request, did, await _own_account(request, user)), headers=_NO_STORE)


@router.post("/widget/api/known/posts")
async def known_posts(request: Request) -> JSONResponse:
    """Which of the posts ``uris`` are in Matrix, and where."""
    _session_user(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    uris = body.get("uris") if isinstance(body, dict) else None
    if not isinstance(uris, list) or len(uris) > _MAX_KNOWN or not all(isinstance(u, str) for u in uris):
        raise HTTPException(400, "uris must be a list of posts.")
    known = {}
    for uri in dict.fromkeys(uris):
        found = await locate_post_by_uri(request.app, uri)
        if found is not None:
            known[uri] = {"room_id": found.room_id, "event_id": found.event_id}
    return JSONResponse({"known": known}, headers=_NO_STORE)


@router.get("/widget/api/browse/profile")
async def browse_profile(request: Request, actor: str) -> JSONResponse:
    user = _session_user(request)
    reference = actor.strip().lstrip("@")
    if parse_account_reference(reference) is None:
        raise HTTPException(400, "That isn't a Bluesky handle.")
    return JSONResponse(await profile_view(request, reference, await _own_account(request, user)), headers=_NO_STORE)


@router.get("/widget/api/browse/profile/posts")
async def browse_profile_posts(request: Request, actor: str, cursor: str = "") -> JSONResponse:
    _session_user(request)
    params: dict[str, Any] = {"actor": actor.strip().lstrip("@"), "limit": _PAGE_SIZE, "filter": "posts_and_author_threads"}
    if cursor:
        params["cursor"] = cursor
    data = await public_get(request, "app.bsky.feed.getAuthorFeed", params)
    if data is None:
        raise HTTPException(502, "Bluesky didn't answer, try again in a moment.")
    return JSONResponse(
        {"posts": await _feed_posts(request, data.get("feed")), "cursor": data.get("cursor") or None}, headers=_NO_STORE
    )


async def _own_profile_record(app: Any, did: str) -> dict[str, Any]:
    """The account's ``app.bsky.actor.profile`` as this PDS has it."""
    try:
        found = await app.state.pds.get_record(did, "app.bsky.actor.profile", "self")
        record = cbor.decode(found[1]) if found is not None else {}
    except Exception:
        logger.info("Could not read the profile record of %s", did, exc_info=True)
        return {}
    return record if isinstance(record, dict) else {}


def _own_blob_url(app: Any, did: str, blob: Any) -> str | None:
    """Where this PDS serves one of the account's own images."""
    ref = blob.get("ref") if isinstance(blob, dict) else None
    cid = ref.get("$link") if isinstance(ref, dict) else str(ref) if ref is not None else ""
    if not cid or not re.fullmatch(r"[a-z2-7]{20,100}", cid):
        return None
    base = app.state.config.bridge.public_base_url.rstrip("/")
    return f"{base}/xrpc/com.atproto.sync.getBlob?did={quote(did, safe='')}&cid={cid}"


@router.get("/widget/api/profile")
async def own_profile(request: Request) -> JSONResponse:
    """The user's own Bluesky profile for the Profile page: what the
    network shows of it, plus the Profile Room's name and topic to edit."""
    user = _session_user(request)
    own = await _own_account(request, user)
    if own is None:
        return JSONResponse({"has_profile": False}, headers=_NO_STORE)
    app = request.app
    handle = app.state.pds.handle_of(own)
    try:
        view = await profile_view(request, own.did, own)
        indexed = True
    except HTTPException:
        # Not (yet) known to the AppView: a new account, or one never
        # announced to the relays.
        # Or one the AppView won't show (taken down): its own record, from
        # this PDS, still has its name and pictures.
        indexed = False
        record = await _own_profile_record(app, own.did)
        view = {
            "did": own.did, "handle": handle, "display_name": str(record.get("displayName") or "") or handle,
            "avatar_url": _own_blob_url(app, own.did, record.get("avatar")),
            "bio_html": _bio_html(str(record.get("description") or "")),
            "banner_url": _own_blob_url(app, own.did, record.get("banner")),
            "followers_count": 0, "follows_count": 0, "posts_count": 0,
            "url": f"https://bsky.app/profile/{handle}", "is_local": True, "is_self": True,
        }
    name = topic = ""
    if own.profile_room_id:
        bot = f"@{app.state.config.appservice.bot_localpart}:{app.state.config.synapse.server_name}"
        for state_type, field_name in (("m.room.name", "name"), ("m.room.topic", "topic")):
            try:
                state = await app.state.synapse.get_room_state(own.profile_room_id, state_type, as_user_id=bot)
            except Exception:
                state = None
            value = str((state or {}).get(field_name) or "")
            if field_name == "name":
                name = value
            else:
                topic = value
    view.update(
        has_profile=True, handle=handle, room_id=own.profile_room_id, indexed=indexed,
        room_name=name, room_topic=topic,
    )
    return JSONResponse(view, headers=_NO_STORE)


# Signing in to the user's own Bluesky account from the page.


# Signing in from the page itself (atproto OAuth): the user's server sends
# their browser back here with a code, which only the page that asked can
# exchange for tokens (it holds the PKCE verifier and the DPoP key, which
# never leave that browser). All the bridge does is pass the code on, and
# say who the page is (client_metadata).
_DIRECT_LOGINS: dict[str, dict[str, Any]] = {}
_DIRECT_LOGIN_SECONDS = 600.0
CLIENT_METADATA_PATH = "/widget/api/direct_login/client_metadata.json"
CALLBACK_PATH = "/widget/api/direct_login/callback"
OAUTH_SCOPE = "atproto transition:generic"


def _prune_direct_logins() -> None:
    now = time.monotonic()
    for state in [s for s, login in _DIRECT_LOGINS.items() if login["expires"] < now]:
        del _DIRECT_LOGINS[state]


@router.post("/widget/api/direct_login/start")
async def direct_login_start(request: Request) -> JSONResponse:
    matrix_user_id = _session_user(request)
    _prune_direct_logins()
    state = secrets.token_urlsafe(32)
    _DIRECT_LOGINS[state] = {
        "user": matrix_user_id, "expires": time.monotonic() + _DIRECT_LOGIN_SECONDS, "code": None, "iss": None, "error": False,
    }
    return JSONResponse({"state": state}, headers=_NO_STORE)


@router.get("/widget/api/direct_login/code")
async def direct_login_code(request: Request, state: str) -> JSONResponse:
    """The code the user's server sent, once it has: handed over once, to
    the user who asked, with the server that says it sent it (``iss``),
    which the page checks."""
    matrix_user_id = _session_user(request)
    _prune_direct_logins()
    login = _DIRECT_LOGINS.get(state)
    if login is None or login["user"] != matrix_user_id:
        raise HTTPException(404, "This sign-in has expired. Please try again.")
    if login["code"] or login["error"]:
        del _DIRECT_LOGINS[state]
    return JSONResponse({"code": login["code"], "iss": login["iss"], "error": login["error"]}, headers=_NO_STORE)


@router.api_route(CALLBACK_PATH, methods=["GET", "HEAD"])
async def direct_login_callback(code: str = "", state: str = "", iss: str = "") -> HTMLResponse:
    _prune_direct_logins()
    login = _DIRECT_LOGINS.get(state)
    if login is not None and not login["code"] and not login["error"]:
        login.update(code=code[:2000] or None, iss=iss[:500] or None, error=not code)
    done = login is not None and bool(code)
    message = "Signed in. You can close this window." if done else "Sign-in was cancelled, or took too long. You can close this window."
    return HTMLResponse(
        f"<!doctype html><html><body style='font-family:sans-serif;padding:2em'><p>{message}</p></body></html>",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _own_base_url(request: Request) -> str:
    """The bridge's address the request came to, if it is one of its own
    (the primary's or an additional domain's), else the primary's."""
    config = request.app.state.config
    policy = getattr(request.app.state, "handle_policy", None)
    bases = [config.bridge.public_base_url, *(policy.additional_base_urls if policy is not None else [])]
    host = request.headers.get("host", "").lower()
    return next((base for base in bases if urlsplit(base).netloc.lower() == host), config.bridge.public_base_url)


@router.api_route(CLIENT_METADATA_PATH, methods=["GET", "HEAD"])
async def direct_login_client_metadata(request: Request) -> JSONResponse:
    """Who the page is to the user's Bluesky server when it signs them in
    (atproto OAuth's client metadata, whose own address is its client_id):
    a public browser client, with no secret, whose tokens are DPoP-bound
    and come back to the bridge's callback."""
    base = _own_base_url(request).rstrip("/")
    return JSONResponse(
        {
            "client_id": base + CLIENT_METADATA_PATH,
            "client_name": "Bluesky Bridge Widget",
            "client_uri": base,
            "redirect_uris": [base + CALLBACK_PATH],
            "scope": OAUTH_SCOPE,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "application_type": "web",
            "dpop_bound_access_tokens": True,
        },
        headers={"Cache-Control": "public, max-age=600"},
    )
