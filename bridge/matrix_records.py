"""Turning Matrix events into ATProto records -- and back into the same
records again, later.

The bridge doesn't keep record content (see ``bridge.record_sources``), so
every conversion here runs at least twice: once when the Matrix event
arrives, and again whenever the record is requested, straight from Synapse.
Both runs must produce identical bytes. That makes each converter a frozen
contract:

- It may depend ONLY on the Matrix event/state itself, never on the clock,
  configuration, or anything else that can differ between runs.
- Once records exist under a version it must never change. To convert
  differently, add ``..._v2`` and write new records with ``"v": 2``;
  existing records keep rebuilding with the version they were made with.

Posts: v1 is the original. v2 adds ``trailing``, a link dropped from the
end of the text because the post quotes what it links to (as the Bluesky
app does with a pasted post link); with no ``trailing`` it is v1. v3
replaces it with ``drop_link_to``, the address of the quoted post: the
link itself is found again in the event (``quoted_link_suffix``) rather
than kept, since it is part of what the user wrote. (Every piece of a
thread carries the address, as only the first carries the quote.) v4 is
v3 with links written as links (``rich_text``): a Markdown ``[label](url)``
reads ``label`` linking to ``url``, as does text only the formatted body
links; and a thread is split away from links where it can be.
v5 is v4 headed "↩ In reply to X's post" when the message answers a post
on another network through another bridge (an MSC4501 social reply that
isn't to a Bluesky post), "post" linking to it (``reply_header``). Kept:
``reply_to``, a dict whose presence makes it v5, holding ``link`` -- the
answered post's address, only when the relation's copy of it lacks one --
and, for an edit whose new content dropped the relation, ``displayname``.
v6 is v5 (``reply_to`` optional, v4 without it) except for an MSC4501
quote or cross-posted reply (``bridge.msc4501_records.classify``): its text
is what the poster wrote (``social.body``), never the body MSC4501 clients
write for other clients ("⤵️ Reply to X's post:", the reply, a permalink).
Every new record is v6; v1-v5 are only read.

Repost cards (``matrix_repost_card``): v1 is the original. A post linking
to something reposted through another bridge sharing the Profile Room
(``repost_card_record_v1``). Kept: ``thumb``, and ``link`` -- the
original's address, only when the card itself doesn't carry it (read once
from the reposted event, which may not stay readable). v2 is a post of
its own instead of a link card, for a card with media or no address
(``repost_card_record_v2``): "🔁 reposted X's post:" ("post" linking to the
original if there is an address), the reposted text, and the card's image
or video embedded. Kept: ``media`` (that embed) and ``link``, as in v1.
v3 is v2 but for the text (``repost_card_record_v3``): a ``social.body``
that is only the attachment's filename (a bridge's stand-in for an
uncaptioned image) is left out, and a card without one takes the reposted
post's, from the relation's inline copy. The embedded media may now come
from that copy too, but ``media`` is kept, so that needs no new version.
New cards with media or no address are v3.
v4 is every new card (``repost_card_record_v4``), matching the Nostr
bridge: "🔁 reposted X's post:", the reposted text with its line breaks
kept (falling back to the inline copy's own ``body``, which a Haven repost
record's copy carries instead of ``social.body``), and "RT: <link>" as the
last line. The embed is ``media`` if kept, else a link card to the
original. Kept: ``media`` and ``link``, as in v3.
v5 is every new card (``repost_card_record_v5``): v4, but an MSC4501 quote
leads with what its poster wrote, and the reposted text is the relation's
inline copy's, never the quote's own ``social.body`` (which is the
caption). Its ``media`` is the quote's own attachment if it has one. Kept:
``media`` and ``link``, as in v4.
v6 is every new card (``repost_card_record_v6``): v5, but the reposted
text leaves out a last line that is only its own link to the post it
quotes in turn (older Nostr bridge copies kept that as a trailing "post"
link, which the card's heading already covers). Kept: as in v5.
v7 is every new card (``repost_card_record_v7``): v6, but reposted text
that is only a Matrix permalink is left out. A repost of a boost carries
the boost card's body, which is just its link to the boosted post (a
Haven repost record copies it into ``social.body``). Kept: as in v6.

Profiles: v1 is the original. v2 adds ``pinned``, the post pinned in the
Profile Room (``{"event_id", "ref"}``, ``ref`` a strong reference to it);
with no ``pinned`` it is v1.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import Any

from bridge.atproto import lexjson
from bridge.msc4501_records import QUOTE, classify, is_bare_name, words_view
from bridge.record_sources import RecordSources
from bridge.synapse_client import SynapseClient

POST_COLLECTION = "app.bsky.feed.post"
PROFILE_COLLECTION = "app.bsky.actor.profile"
PROFILE_RKEY = "self"

# Bluesky's limits are in graphemes (300 for a post, 64 for a display name,
# 256 for a bio). A grapheme is one or more code points, so staying within
# the same number of CODE POINTS is always within the limit -- stricter
# than necessary for text with combined characters or emoji sequences, but
# needs no Unicode segmentation data, which would itself have to be frozen.
MAX_POST_LENGTH = 300
# A message longer than one post becomes a thread; beyond this many posts
# it is refused rather than flooding followers' timelines.
MAX_THREAD_POSTS = 25
_MAX_DISPLAY_NAME_LENGTH = 64
_MAX_DESCRIPTION_LENGTH = 256

MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
EXTERNAL_EMBED_TYPE = "app.bsky.embed.external"
RECORD_EMBED_TYPE = "app.bsky.embed.record"
RECORD_WITH_MEDIA_EMBED_TYPE = "app.bsky.embed.recordWithMedia"

# MSC4501 fields read from a repost card (as in bridge.msc4501; repeated
# here so this module stays free of other bridge imports).
_SOCIAL_RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
_SOCIAL_REL_TYPE_REPOST = "org.matrix.msc4501.social.repost"
_SOCIAL_REL_TYPE_REPLY = "org.matrix.msc4501.social.reply"
_SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
_SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"
_MAX_LINK_LENGTH = 2000
_MAX_CARD_TITLE_LENGTH = 64
_MAX_CARD_DESCRIPTION_LENGTH = 300

_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}"


def _timestamp(origin_server_ts: int) -> str:
    moment = datetime.fromtimestamp(origin_server_ts / 1000, tz=timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def is_redacted(event: dict[str, Any]) -> bool:
    return "redacted_because" in (event.get("unsigned") or {}) or not event.get("content")


def media_filename(event: dict[str, Any]) -> str:
    """The name of the file a media message carries. Matrix puts it in
    ``filename`` when the message also has a caption, else in ``body``."""
    content = event.get("content") or {}
    filename = content.get("filename")
    if isinstance(filename, str) and filename:
        return filename
    body = content.get("body")
    return body if isinstance(body, str) and body else "file"


def message_body(content: dict[str, Any]) -> str:
    """A message's body without the quoted "> ..." fallback that some
    clients prepend to a reply -- the text the sender actually wrote."""
    body = content.get("body")
    if not isinstance(body, str):
        return ""
    if ((content.get("m.relates_to") or {}).get("m.in_reply_to") or {}).get("event_id"):
        lines = body.split("\n")
        while lines and lines[0].startswith(">"):
            lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
        body = "\n".join(lines)
    return body


def post_text(event: dict[str, Any], *, offset: int = 0, trailing: str | None = None) -> str | None:
    """The text a Matrix message would post: a text message's body, or a
    media message's caption (possibly empty). ``None`` if the message is of
    a kind that can't be a post at all.

    ``offset`` skips that many leading characters of the body: how a
    command's own argument (``]repost <caption>``) becomes a post without
    the command word. ``trailing`` is dropped from the end of the text if
    it is there: a link the post quotes instead, which may leave a text
    message with no text of its own."""
    content = event.get("content") or {}
    msgtype = content.get("msgtype")
    body = message_body(content)[offset:].strip()
    if trailing and body.endswith(trailing):
        body = body[: -len(trailing)].rstrip()
    if msgtype == "m.text":
        return body if body or trailing else None
    if msgtype in MEDIA_MSGTYPES:
        filename = content.get("filename")
        has_caption = isinstance(filename, str) and filename and filename != content.get("body")
        return body if has_caption else ""
    return None


def split_text(text: str, limit: int = MAX_POST_LENGTH) -> list[str]:
    """``text`` cut into pieces of at most ``limit`` characters, breaking
    at whitespace where there is any in the second half of a piece (so a
    single very long word doesn't leave a nearly empty post before it)."""
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        window = rest[: limit + 1]
        cut = max(window.rfind(" "), window.rfind("\n"))
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    parts.append(rest)
    return parts


def post_parts(event: dict[str, Any], *, offset: int = 0, trailing: str | None = None) -> list[str] | None:
    """The text of each post this message becomes: one, or a thread of
    several if it is longer than a post may be. ``None`` if the message
    can't be a post."""
    text = post_text(event, offset=offset, trailing=trailing)
    return None if text is None else split_text(text)


def link_urls(text: str) -> list[str]:
    """Every link in ``text``, as ``_link_facets`` marks them up."""
    return [match.group(0).rstrip(_URL_TRAILING_PUNCTUATION) for match in _URL_RE.finditer(text)]


def _link_facets(text: str) -> list[dict[str, Any]]:
    # Links are only clickable on Bluesky if marked up as "facets", which
    # address the text by UTF-8 byte offset.
    facets = []
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(_URL_TRAILING_PUNCTUATION)
        start = len(text[: match.start()].encode("utf-8"))
        facets.append(
            {
                "index": {"byteStart": start, "byteEnd": start + len(url.encode("utf-8"))},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
            }
        )
    return facets


# v4 links (``rich_text``). A Markdown link's address may hold one level of
# balanced parentheses, as Wikipedia's often do.
_MARKDOWN_LINK_RE = re.compile(r"\[([^\[\]\n]+)\]\((https?://(?:[^\s()<>\"']|\([^\s()<>\"']*\))+)\)")
_HTML_ANCHOR_RE = re.compile(r"<a\s[^>]*?href=(\"[^\"]*\"|'[^']*')[^>]*>(.*?)</a\s*>", re.IGNORECASE | re.DOTALL)
_HTML_REPLY_FALLBACK_RE = re.compile(r"<mx-reply>.*?</mx-reply>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WEB_LINK_RE = re.compile(r"https?://[^\s<>\"']+")
_LinkSpan = tuple[int, int, str]  # start and end (code points) in the text, and the address


def _html_links(content: dict[str, Any]) -> list[tuple[str, str]] | None:
    """``(address, text)`` of each web link in the message's formatted
    body, leaving out the quoted reply fallback and links to Matrix users
    or rooms. ``None`` if the message has no formatted body."""
    formatted = content.get("formatted_body")
    if content.get("format") != "org.matrix.custom.html" or not isinstance(formatted, str):
        return None
    links = []
    for match in _HTML_ANCHOR_RE.finditer(_HTML_REPLY_FALLBACK_RE.sub("", formatted)):
        address = html.unescape(match.group(1)[1:-1]).strip()
        text = html.unescape(_HTML_TAG_RE.sub("", match.group(2))).strip()
        if _WEB_LINK_RE.fullmatch(address) and not address.startswith("https://matrix.to/"):
            links.append((address, text))
    return links


def rich_text(text: str, content: dict[str, Any]) -> tuple[str, list[_LinkSpan]]:
    """``text`` as it reads with its links written as links, and where those
    links are:

    - ``[label](address)`` (Markdown, as Matrix clients send a link in the
      plain body) reads ``label``. If the message has a formatted body, it
      must link to that address too, so Markdown-looking text the sender's
      client didn't treat as a link (in a code block, say) stays as it is;
    - a bare address is a link to itself, as in every version;
    - text the formatted body links somewhere that the plain body doesn't
      say (a client that sends only the label there) links its first
      occurrence not already part of a link.
    """
    html_links = _html_links(content)
    addresses = None if html_links is None else {address for address, _ in html_links}
    pieces: list[str] = []
    links: list[_LinkSpan] = []
    length = position = 0
    for match in _MARKDOWN_LINK_RE.finditer(text):
        label, address = match.group(1).strip(), match.group(2)
        if not label or (addresses is not None and address not in addresses):
            continue
        before = text[position : match.start()]
        pieces += [before, label]
        links.append((length + len(before), length + len(before) + len(label), address))
        length += len(before) + len(label)
        position = match.end()
    pieces.append(text[position:])
    plain = "".join(pieces)

    def overlaps(start: int, end: int) -> bool:
        return any(start < link_end and link_start < end for link_start, link_end, _ in links)

    for match in _URL_RE.finditer(plain):
        url = match.group(0).rstrip(_URL_TRAILING_PUNCTUATION)
        if not overlaps(match.start(), match.start() + len(url)):
            links.append((match.start(), match.start() + len(url), url))
    for address, label in html_links or ():
        if not label or any(linked == address for _, _, linked in links):
            continue
        start = plain.find(label)
        while start != -1 and overlaps(start, start + len(label)):
            start = plain.find(label, start + 1)
        if start != -1:
            links.append((start, start + len(label), address))
    return plain, sorted(links)


def _split_rich(text: str, links: list[_LinkSpan], limit: int) -> list[tuple[str, list[dict[str, Any]]]]:
    """``split_text``, but each piece comes with its link facets, and a piece
    breaks at whitespace outside a link if there is any in its second half
    (a link that must be cut anyway links from both pieces)."""

    def inside_link(at: int) -> bool:
        return any(start < at < end for start, end, _ in links)

    bounds: list[tuple[int, int]] = []
    offset = 0
    while len(text) - offset > limit:
        window = text[offset : offset + limit + 1]
        breaks = [i for i, char in enumerate(window) if char in " \n"]
        outside = [i for i in breaks if not inside_link(offset + i)]
        cut = max(outside, default=-1)
        if cut < limit // 2:
            cut = max(breaks, default=-1)
        if cut < limit // 2:
            cut = limit
        piece = text[offset : offset + cut].rstrip()
        bounds.append((offset, offset + len(piece)))
        rest = text[offset + cut :]
        offset += cut + len(rest) - len(rest.lstrip())
    bounds.append((offset, len(text)))

    parts = []
    for begin, finish in bounds:
        piece = text[begin:finish]
        facets = []
        for start, end, address in links:
            start, end = max(start, begin), min(end, finish)
            if start >= end:
                continue
            byte_start = len(piece[: start - begin].encode("utf-8"))
            facets.append(
                {
                    "index": {"byteStart": byte_start, "byteEnd": byte_start + len(piece[start - begin : end - begin].encode("utf-8"))},
                    "features": [{"$type": "app.bsky.richtext.facet#link", "uri": address}],
                }
            )
        parts.append((piece, facets))
    return parts


def rich_parts(text: str, content: dict[str, Any], limit: int = MAX_POST_LENGTH) -> list[tuple[str, list[dict[str, Any]]]]:
    """``text`` (from a message with ``content``) as pieces of at most
    ``limit`` characters, each with the facets that make its links links."""
    plain, links = rich_text(text, content)
    return _split_rich(plain, links, limit)


def social_reply_relation(content: dict[str, Any]) -> dict[str, Any] | None:
    """The MSC4501 reply relation on a message: what it answers, as another
    bridge (or its widget) marks a reply to a post on its network."""
    relation = content.get(_SOCIAL_RELATES_TO_FIELD)
    if isinstance(relation, dict) and relation.get("rel_type") == _SOCIAL_REL_TYPE_REPLY:
        return relation
    return None


def reply_header_link(event: dict[str, Any]) -> str | None:
    """The answered post's address, from the reply relation's own copy of
    that post, if it carries a usable one."""
    inner = (social_reply_relation(event.get("content") or {}) or {}).get("content")
    return external_url({"content": inner}) if isinstance(inner, dict) else None


def reply_header(event: dict[str, Any], kept: dict[str, Any] | None) -> tuple[str, list[_LinkSpan]] | None:
    """v5's header and its link: "⤵️ Reply to X's post:", "post" linking to
    the answered post. From the event's reply relation, else from ``kept``
    (an edit that dropped it); ``None`` if neither says what is answered."""
    relation = social_reply_relation(event.get("content") or {})
    kept = kept or {}
    if relation is not None:
        name, link = relation.get("displayname"), reply_header_link(event) or kept.get("link")
    elif "displayname" in kept or "link" in kept:
        name, link = kept.get("displayname"), kept.get("link")
    else:
        return None
    author = _clip(name, _MAX_CARD_TITLE_LENGTH) if isinstance(name, str) and name.strip() else ""
    # Same emoji/wording/colon as every sibling bridge's own reply header
    # (confirmed drifted -- "↩ In reply to", no colon -- until 2026-11-27).
    text = f"⤵️ Reply to {author}'s post:" if author else "⤵️ Reply to a post:"
    span = (len(text) - len("post:"), len(text) - len(":"), link)
    return text, [span] if isinstance(link, str) and link else []


def rich_post_parts(
    event: dict[str, Any],
    *,
    offset: int = 0,
    trailing: str | None = None,
    reply_to: dict[str, Any] | None = None,
) -> list[tuple[str, list[dict[str, Any]]]] | None:
    """v4's ``post_parts``: each post's text and link facets. With
    ``reply_to`` (v5), headed by ``reply_header``."""
    text = post_text(event, offset=offset, trailing=trailing)
    if text is None:
        return None
    return _rich_headed_parts(text, event.get("content") or {}, event, reply_to)


def _rich_headed_parts(
    text: str, content: dict[str, Any], event: dict[str, Any], reply_to: dict[str, Any] | None
) -> list[tuple[str, list[dict[str, Any]]]]:
    """``text`` (its links read from ``content``) as posts, headed by
    ``reply_header`` of ``event`` when ``reply_to`` is given."""
    if reply_to is None:
        return rich_parts(text, content)
    plain, links = rich_text(text, content)
    header = reply_header(event, reply_to)
    if header is not None:
        header_text, header_links = header
        shift = len(header_text) + 2 if plain else len(header_text)
        plain = f"{header_text}\n\n{plain}" if plain else header_text
        links = header_links + [(start + shift, end + shift, address) for start, end, address in links]
    return _split_rich(plain, links, MAX_POST_LENGTH)


# A post's web address, as bsky.app (and other ATProto web clients) write it:
# the account (handle or DID) and the post's record key.
POST_LINK_RE = re.compile(r"^https?://[^/]+/profile/([^/?#]+)/post/([A-Za-z0-9._:~-]+)/?$")


def quoted_link_suffix(event: dict[str, Any], *, offset: int = 0, quoted: str | None = None) -> str | None:
    """The link to post ``quoted`` that ends the message's text, if it does
    -- what a quote-post drops from its text. It must be the last link and
    nothing may follow it, and its record key must be the quoted post's.
    (The account in it isn't compared: a handle can't be checked without
    asking the network, and a record key is unique enough on its own.)"""
    if not quoted:
        return None
    body = message_body(event.get("content") or {})[offset:].strip()
    urls = link_urls(body)
    if not urls or not body.endswith(urls[-1]):
        return None
    match = POST_LINK_RE.match(urls[-1])
    if match is None or quoted.rsplit("/", 1)[-1] != match.group(2):
        return None
    return urls[-1]


def post_record_v1(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
) -> dict[str, Any] | None:
    return post_record_v2(event, part=part, embed=embed, reply=reply, offset=offset)


def post_record_v2(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    trailing: str | None = None,
) -> dict[str, Any] | None:
    """The ``app.bsky.feed.post`` for piece ``part`` of a Matrix message;
    ``None`` if the event can no longer produce it (redacted, not a
    postable kind).

    ``embed`` (attached media) and ``reply`` (the link to the previous
    piece of a thread) are not derivable from the event -- they hold blob
    hashes and record addresses fixed when the post was first made -- so
    the caller supplies them. The one exception is a link card's title,
    which is the file's name and so is taken from the event here rather
    than kept anywhere else.

    ``trailing`` (v2 only; v1 is v2 without it): see ``post_text``.
    v3 is v2 with ``trailing`` found in the event (``post_record_v3``).
    """
    if is_redacted(event):
        return None
    parts = post_parts(event, offset=offset, trailing=trailing)
    if parts is None or part >= len(parts):
        return None
    text = parts[part]
    return _post_record(event, text, _link_facets(text), embed=embed, reply=reply)


def _post_record(
    event: dict[str, Any],
    text: str,
    facets: list[dict[str, Any]],
    *,
    embed: dict[str, Any] | None,
    reply: dict[str, Any] | None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "$type": POST_COLLECTION,
        "text": text,
        "createdAt": _timestamp(int(event.get("origin_server_ts", 0))),
    }
    if facets:
        record["facets"] = facets
    if embed is not None:
        if embed.get("$type") == EXTERNAL_EMBED_TYPE:
            embed = {**embed, "external": {**embed["external"], "title": media_filename(event)}}
        elif embed.get("$type") == RECORD_WITH_MEDIA_EMBED_TYPE and embed["media"].get("$type") == EXTERNAL_EMBED_TYPE:
            media = embed["media"]
            embed = {**embed, "media": {**media, "external": {**media["external"], "title": media_filename(event)}}}
        record["embed"] = embed
    if reply is not None:
        record["reply"] = reply
    return record


def post_record_v3(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    drop_link_to: str | None = None,
) -> dict[str, Any] | None:
    """v2, but the dropped link is found in the event rather than stored:
    the link to post ``drop_link_to`` ending the text, if there is one."""
    trailing = quoted_link_suffix(event, offset=offset, quoted=drop_link_to)
    return post_record_v2(event, part=part, embed=embed, reply=reply, offset=offset, trailing=trailing)


def post_record_v4(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    drop_link_to: str | None = None,
) -> dict[str, Any] | None:
    """v3, with links written as links (``rich_text``)."""
    return post_record_v5(event, part=part, embed=embed, reply=reply, offset=offset, drop_link_to=drop_link_to)


def post_record_v5(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    drop_link_to: str | None = None,
    reply_to: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """v4, headed "↩ In reply to X's post" (``reply_header``) when
    ``reply_to`` is given (always, for v5; v4 is v5 without it)."""
    if is_redacted(event):
        return None
    trailing = quoted_link_suffix(event, offset=offset, quoted=drop_link_to)
    parts = rich_post_parts(event, offset=offset, trailing=trailing, reply_to=reply_to)
    if parts is None or part >= len(parts):
        return None
    text, facets = parts[part]
    return _post_record(event, text, facets, embed=embed, reply=reply)


def post_text_v6(event: dict[str, Any], *, offset: int = 0, trailing: str | None = None) -> str | None:
    """v6's ``post_text``: for an MSC4501 quote or cross-posted reply, what
    its poster wrote (``bridge.msc4501_records.classify``), never the body
    written for other clients; any other message's as before."""
    view = words_view(event)
    if view is None:
        return post_text(event, offset=offset, trailing=trailing)
    msgtype = (event.get("content") or {}).get("msgtype")
    text = post_text(view, trailing=trailing)
    if msgtype == "m.text":
        return text
    return (text or "") if msgtype in MEDIA_MSGTYPES else None


def quoted_link_suffix_v6(event: dict[str, Any], *, offset: int = 0, quoted: str | None = None) -> str | None:
    """``quoted_link_suffix`` of the text ``post_text_v6`` reads."""
    view = words_view(event)
    return quoted_link_suffix(event, offset=offset, quoted=quoted) if view is None else quoted_link_suffix(view, quoted=quoted)


def rich_post_parts_v6(
    event: dict[str, Any],
    *,
    offset: int = 0,
    trailing: str | None = None,
    reply_to: dict[str, Any] | None = None,
) -> list[tuple[str, list[dict[str, Any]]]] | None:
    """``rich_post_parts`` of the text ``post_text_v6`` reads."""
    view = words_view(event)
    if view is None:
        return rich_post_parts(event, offset=offset, trailing=trailing, reply_to=reply_to)
    text = post_text_v6(event, trailing=trailing)
    if text is None:
        return None
    return _rich_headed_parts(text, view["content"], event, reply_to)


def post_record_v6(
    event: dict[str, Any],
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    drop_link_to: str | None = None,
    reply_to: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """v5 (``reply_to`` optional: v4 without it), but an MSC4501 quote or
    cross-posted reply says what its poster wrote (``post_text_v6``)."""
    if is_redacted(event):
        return None
    trailing = quoted_link_suffix_v6(event, offset=offset, quoted=drop_link_to)
    parts = rich_post_parts_v6(event, offset=offset, trailing=trailing, reply_to=reply_to)
    if parts is None or part >= len(parts):
        return None
    text, facets = parts[part]
    return _post_record(event, text, facets, embed=embed, reply=reply)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def repost_relation(content: dict[str, Any]) -> dict[str, Any] | None:
    """The MSC4501 repost relation on a message, if it is a repost card."""
    relation = content.get(_SOCIAL_RELATES_TO_FIELD)
    if isinstance(relation, dict) and relation.get("rel_type") == _SOCIAL_REL_TYPE_REPOST:
        return relation
    return None


def external_url(event: dict[str, Any]) -> str | None:
    """An event's ``external_url`` -- where what it shows is on the web, as
    the bridges set it on what they mirror -- if it is a usable link."""
    url = (event.get("content") or {}).get("external_url")
    if isinstance(url, str) and len(url) <= _MAX_LINK_LENGTH and re.fullmatch(r"https?://[^\s<>\"']+", url):
        return url
    return None


def repost_card_record_v1(
    event: dict[str, Any], *, thumb: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """The post standing for a repost made through another bridge -- of a
    fediverse or Nostr post, say, which Bluesky can't repost natively:
    "🔁 reposted X's post:" with a link card to the original, titled with
    its author and described with its text. ``thumb`` (a blob of the
    card's preview image) is fixed when the post is first made, so the
    caller supplies it, as it does ``link`` when the card has no
    ``external_url`` of its own. ``None`` if the event can't produce it
    (redacted, not a repost card, no link to the original)."""
    if is_redacted(event):
        return None
    content = event.get("content") or {}
    relation = repost_relation(content)
    link = external_url(event) or link
    if relation is None or link is None:
        return None
    name = relation.get("displayname")
    author = _clip(name, _MAX_CARD_TITLE_LENGTH) if isinstance(name, str) and name.strip() else ""
    text = content.get(_SOCIAL_BODY_FIELD)
    external: dict[str, Any] = {
        "uri": link,
        "title": author or link,
        "description": _clip(text, _MAX_CARD_DESCRIPTION_LENGTH) if isinstance(text, str) else "",
    }
    if thumb is not None:
        external["thumb"] = thumb
    return {
        "$type": POST_COLLECTION,
        # Same lowercase "reposted" + colon as every sibling bridge's own
        # repost header (confirmed drifted -- capitalized, no colon --
        # until 2026-11-27). No facet needed here: "post" isn't a link in
        # this version, the embed card below is.
        "text": f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:",
        "createdAt": _timestamp(int(event.get("origin_server_ts", 0))),
        "embed": {"$type": EXTERNAL_EMBED_TYPE, "external": external},
    }


def repost_card_record_v2(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """v1, but a post of its own rather than a link card: "🔁 reposted X's
    post:", with "post" linking to the original if there is an address, the
    reposted text below, and ``media`` (an images or video embed of the
    card's own media, fixed when the post is first made) embedded. ``None``
    if the event can't produce it (redacted, not a repost card, nothing to
    show: no media, text or address)."""
    if is_redacted(event):
        return None
    content = event.get("content") or {}
    relation = repost_relation(content)
    if relation is None:
        return None
    said = content.get(_SOCIAL_BODY_FIELD)
    said = said if isinstance(said, str) and said.strip() else ""
    return _repost_card_post(event, relation, said, media=media, link=link)


def repost_card_record_v3(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """v2, but the reposted text is ``repost_card_text``'s."""
    if is_redacted(event):
        return None
    content = event.get("content") or {}
    relation = repost_relation(content)
    if relation is None:
        return None
    return _repost_card_post(event, relation, repost_card_text(content), media=media, link=link)


def repost_card_record_v4(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """Every repost card, as the Nostr bridge's: "🔁 reposted X's post:",
    the reposted text with its line breaks (``repost_card_text_v2``), and
    "RT: <link>" as the last line, the link a link facet. ``media`` is
    embedded if there is any, or else a link card to the original titled
    with its author. ``None`` if the event can't produce it (redacted, not
    a repost card, nothing to show: no media, text or address)."""
    return _repost_card_v4(event, media=media, link=link, text_of=repost_card_text_v2)


def _repost_card_v4(
    event: dict[str, Any], *, media: dict[str, Any] | None, link: str | None, text_of: Any
) -> dict[str, Any] | None:
    if is_redacted(event):
        return None
    content = event.get("content") or {}
    relation = repost_relation(content)
    if relation is None:
        return None
    link = external_url(event) or link
    said = text_of(content)
    if media is None and link is None and not said:
        return None
    name = relation.get("displayname")
    author = _clip(name, _MAX_CARD_TITLE_LENGTH) if isinstance(name, str) and name.strip() else ""
    heading = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    footer = f"RT: {link}" if link is not None else ""
    room = MAX_POST_LENGTH - len(heading) - (len(footer) + 2 if footer else 0) - 2
    said = _clip_keeping_lines(said, room) if said and room > 1 else ""
    text = "\n\n".join(part for part in (heading, said, footer) if part)
    record: dict[str, Any] = {"$type": POST_COLLECTION, "text": text}
    if link is not None:
        start = len(text[: -len(link)].encode("utf-8"))
        record["facets"] = [
            {
                "index": {"byteStart": start, "byteEnd": start + len(link.encode("utf-8"))},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link}],
            }
        ]
    record["createdAt"] = _timestamp(int(event.get("origin_server_ts", 0)))
    if media is not None:
        record["embed"] = media
    elif link is not None:
        record["embed"] = {
            "$type": EXTERNAL_EMBED_TYPE,
            "external": {"uri": link, "title": author or link, "description": ""},
        }
    return record


def repost_card_record_v5(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """v4, but an MSC4501 quote (``bridge.msc4501_records.classify``) leads
    with what its poster wrote, its links as links, and the reposted text
    is the relation's inline copy's (``quoted_post_text``), never the
    quote's own ``social.body``. ``media`` is then the quote's own
    attachment if it has one. Anything else is v4."""
    return _repost_card_v5(event, media=media, link=link, quoted_of=quoted_post_text, text_of=repost_card_text_v2)


def repost_card_record_v6(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """v5, but the reposted text leaves out a last line that is only its
    link to the post it quotes in turn (``quoted_post_text_v2``,
    ``repost_card_text_v3``)."""
    return _repost_card_v5(event, media=media, link=link, quoted_of=quoted_post_text_v2, text_of=repost_card_text_v3)


_MATRIX_PERMALINK_ONLY_RE = re.compile(r"\s*(?:https://matrix\.to/#/|matrix:)\S+\s*")


def _without_bare_permalink(said: str) -> str:
    """``said``, or "" when it is only a Matrix permalink."""
    return "" if said and _MATRIX_PERMALINK_ONLY_RE.fullmatch(said) else said


def quoted_post_text_v3(content: dict[str, Any]) -> str:
    """``quoted_post_text_v2``, but never only a Matrix permalink."""
    return _without_bare_permalink(quoted_post_text_v2(content))


def repost_card_text_v4(content: dict[str, Any]) -> str:
    """``repost_card_text_v3``, but never only a Matrix permalink."""
    return _without_bare_permalink(repost_card_text_v3(content))


def repost_card_record_v7(
    event: dict[str, Any], *, media: dict[str, Any] | None = None, link: str | None = None
) -> dict[str, Any] | None:
    """v6, but reposted text that is only a Matrix permalink (a boost
    card's body) is left out (``quoted_post_text_v3``,
    ``repost_card_text_v4``)."""
    return _repost_card_v5(event, media=media, link=link, quoted_of=quoted_post_text_v3, text_of=repost_card_text_v4)


def _repost_card_v5(
    event: dict[str, Any], *, media: dict[str, Any] | None, link: str | None, quoted_of: Any, text_of: Any
) -> dict[str, Any] | None:
    if is_redacted(event):
        return None
    content = event.get("content") or {}
    relation = repost_relation(content)
    record = classify(content)
    if relation is None or record.kind != QUOTE:
        return _repost_card_v4(event, media=media, link=link, text_of=text_of)
    link = external_url(event) or link
    view = words_view(event) or {}
    caption, caption_links = rich_text(record.text, view.get("content") or {})
    said = quoted_of(content)
    if media is None and link is None and not said and not caption:
        return None
    name = relation.get("displayname")
    author = _clip(name, _MAX_CARD_TITLE_LENGTH) if isinstance(name, str) and name.strip() else ""
    heading = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    footer = f"RT: {link}" if link is not None else ""
    fixed = len(heading) + (len(footer) + 2 if footer else 0)
    room = MAX_POST_LENGTH - fixed - 2
    if room < 2:
        caption, caption_links = "", []
    elif len(caption) > room:
        cut = caption[: room - 1].rstrip()
        caption = cut + "…"
        caption_links = [(start, min(end, len(cut)), address) for start, end, address in caption_links if start < len(cut)]
    room = MAX_POST_LENGTH - fixed - (len(caption) + 2 if caption else 0) - 2
    said = _clip_keeping_lines(said, room) if said and room > 1 else ""
    text = "\n\n".join(part for part in (caption, heading, said, footer) if part)
    facets = []
    for start, end, address in caption_links:
        byte_start = len(text[:start].encode("utf-8"))
        facets.append(
            {
                "index": {"byteStart": byte_start, "byteEnd": byte_start + len(text[start:end].encode("utf-8"))},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": address}],
            }
        )
    if link is not None:
        start = len(text[: -len(link)].encode("utf-8"))
        facets.append(
            {
                "index": {"byteStart": start, "byteEnd": start + len(link.encode("utf-8"))},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link}],
            }
        )
    result: dict[str, Any] = {"$type": POST_COLLECTION, "text": text}
    if facets:
        result["facets"] = facets
    result["createdAt"] = _timestamp(int(event.get("origin_server_ts", 0)))
    if media is not None:
        result["embed"] = media
    elif link is not None:
        result["embed"] = {
            "$type": EXTERNAL_EMBED_TYPE,
            "external": {"uri": link, "title": author or link, "description": ""},
        }
    return result


def quoted_post_text(content: dict[str, Any]) -> str:
    """The quoted post's own text, from the quote's relation's inline copy
    of it: its ``social.body``, else its body, but not a bare file name or
    a copy that is itself a repost without ``social.body``."""
    relation = repost_relation(content) or {}
    inline = relation.get("content") if isinstance(relation.get("content"), dict) else {}
    said = inline.get(_SOCIAL_BODY_FIELD)
    if isinstance(said, str) and said.strip():
        return "" if said.strip() == inline.get("filename") else said
    body = inline.get("body")
    if not isinstance(body, str) or not body.strip() or repost_relation(inline) is not None or is_bare_name(inline):
        return ""
    return body


def quoted_post_text_v2(content: dict[str, Any]) -> str:
    """``quoted_post_text``, without a last line that is only the quoted
    post's own link to the post it quotes in turn (``_without_quoted_link``)."""
    said = quoted_post_text(content)
    relation = repost_relation(content) or {}
    inline = relation.get("content") if isinstance(relation.get("content"), dict) else {}
    if said and said == inline.get(_SOCIAL_BODY_FIELD):
        return _without_quoted_link(said, inline)
    return said


def repost_card_text_v3(content: dict[str, Any]) -> str:
    """``repost_card_text_v2``, without a last line that is only a link to
    the post the reposted text quotes (``_without_quoted_link``)."""
    said = repost_card_text_v2(content)
    relation = repost_relation(content) or {}
    inline = relation.get("content") if isinstance(relation.get("content"), dict) else {}
    for holder in (content, inline):
        if said and said == holder.get(_SOCIAL_BODY_FIELD):
            return _without_quoted_link(said, holder)
    return said


_TRAILING_LINK_RE = re.compile(r'(?:\s|<br\s*/?>)*<a href="([^"]*)">([^<]*)</a>\s*$')


def _without_quoted_link(text: str, holder: dict[str, Any]) -> str:
    """``text`` (``holder``'s ``social.body``) without a last line that is
    only a link to the post ``holder`` itself reposts or quotes, which the
    card already shows: older Nostr bridge copies kept a quote's own
    nostr: link as a trailing "post" link."""
    relation = holder.get(_SOCIAL_RELATES_TO_FIELD)
    target = relation.get("event_id") if isinstance(relation, dict) else None
    formatted = holder.get(_SOCIAL_FORMATTED_BODY_FIELD)
    if not isinstance(target, str) or not target or not isinstance(formatted, str):
        return text
    match = _TRAILING_LINK_RE.search(formatted)
    if match is None or target not in html.unescape(match.group(1)):
        return text
    label = html.unescape(match.group(2))
    stripped = text.rstrip()
    if not label or not stripped.endswith(label):
        return text
    head = stripped[: -len(label)]
    if head and not head.endswith("\n"):
        return text
    return head.rstrip()


def _clip_keeping_lines(text: str, limit: int) -> str:
    """``_clip``, but keeping the text's line breaks (blank lines squeezed
    to one)."""
    lines = [" ".join(line.split()) for line in text.strip().splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def repost_card_text_v2(content: dict[str, Any]) -> str:
    """``repost_card_text``, falling back to the inline copy's own ``body``
    when it has no ``social.body`` (as a Haven repost record's copy of a
    mirrored post), unless that copy is itself a repost card."""
    said = repost_card_text(content)
    if said:
        return said
    relation = repost_relation(content) or {}
    inline = relation.get("content") if isinstance(relation.get("content"), dict) else {}
    body = inline.get("body")
    if not isinstance(body, str) or not body.strip() or repost_relation(inline) is not None:
        return ""
    filenames = {name.strip() for name in (content.get("filename"), inline.get("filename")) if isinstance(name, str)}
    return "" if body.strip() in filenames else body


def repost_card_text(content: dict[str, Any]) -> str:
    """The reposted post's text: the card's ``social.body``, or else that of
    the relation's inline copy of the post -- but not a bare filename,
    which a bridge puts there for an image or video without a caption."""
    relation = repost_relation(content) or {}
    inline = relation.get("content") if isinstance(relation.get("content"), dict) else {}
    filenames = {name.strip() for name in (content.get("filename"), inline.get("filename")) if isinstance(name, str)}
    for candidate in (content, inline):
        said = candidate.get(_SOCIAL_BODY_FIELD)
        if isinstance(said, str) and said.strip():
            return "" if said.strip() in filenames else said
    return ""


def _repost_card_post(
    event: dict[str, Any],
    relation: dict[str, Any],
    said: str,
    *,
    media: dict[str, Any] | None,
    link: str | None,
) -> dict[str, Any] | None:
    link = external_url(event) or link
    if media is None and link is None and not said:
        return None
    name = relation.get("displayname")
    author = _clip(name, _MAX_CARD_TITLE_LENGTH) if isinstance(name, str) and name.strip() else ""
    # Same lowercase "reposted" + colon as every sibling bridge's own
    # repost header (confirmed drifted -- capitalized, no colon -- until
    # 2026-11-27). The colon sits right after the "post" word, which is
    # still what the facet below links -- not the colon itself.
    text = f"🔁 reposted {author}'s post:" if author else "🔁 reposted a post:"
    record: dict[str, Any] = {"$type": POST_COLLECTION, "text": text}
    if link is not None:
        start = len(text[: -len("post:")].encode("utf-8"))
        record["facets"] = [
            {
                "index": {"byteStart": start, "byteEnd": start + len("post".encode("utf-8"))},
                "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link}],
            }
        ]
    if said:
        record["text"] = f"{text}\n\n{_clip(said, MAX_POST_LENGTH - len(text) - 2)}"
    record["createdAt"] = _timestamp(int(event.get("origin_server_ts", 0)))
    if media is not None:
        record["embed"] = media
    return record


def repost_card_source(
    room_id: str,
    event_id: str,
    *,
    thumb: dict[str, Any] | None = None,
    media: dict[str, Any] | None = None,
    link: str | None = None,
    v: int = 1,
) -> dict[str, Any]:
    """``thumb`` is v1's, ``media`` v2's."""
    source: dict[str, Any] = {"kind": "matrix_repost_card", "v": v, "room_id": room_id, "event_id": event_id}
    if link is not None:
        source["link"] = link
    if thumb is not None:
        source["thumb"] = lexjson.to_json(thumb)
    if media is not None:
        source["media"] = lexjson.to_json(media)
    return source


def profile_record_v1(
    name: str | None,
    topic: str | None,
    *,
    avatar: dict[str, Any] | None = None,
    banner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``app.bsky.actor.profile`` from a Profile Room's name and topic,
    plus blob references for its avatar and banner (prepared and recorded
    by ``bridge.profile_sync`` when either image changes)."""
    record: dict[str, Any] = {"$type": PROFILE_COLLECTION}
    if name and name.strip():
        record["displayName"] = name.strip()[:_MAX_DISPLAY_NAME_LENGTH]
    if topic and topic.strip():
        record["description"] = topic.strip()[:_MAX_DESCRIPTION_LENGTH]
    if avatar is not None:
        record["avatar"] = avatar
    if banner is not None:
        record["banner"] = banner
    return record


def profile_record_v2(
    name: str | None,
    topic: str | None,
    *,
    avatar: dict[str, Any] | None = None,
    banner: dict[str, Any] | None = None,
    pinned_post: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """v1 plus ``pinnedPost``: the post pinned in the Profile Room, as a
    strong reference fixed when it was pinned (see ``bridge.profile_sync``)."""
    record = profile_record_v1(name, topic, avatar=avatar, banner=banner)
    if pinned_post is not None:
        record["pinnedPost"] = pinned_post
    return record


def post_source(
    room_id: str,
    event_id: str,
    *,
    part: int = 0,
    embed: dict[str, Any] | None = None,
    reply: dict[str, Any] | None = None,
    offset: int = 0,
    drop_link_to: str | None = None,
    reply_to: dict[str, Any] | None = None,
) -> dict[str, Any]:
    # Every new record is v6 (v4 and v5 are only read).
    source: dict[str, Any] = {
        "kind": "matrix_post",
        "v": 6,
        "room_id": room_id,
        "event_id": event_id,
        "part": part,
    }
    if offset:
        source["offset"] = offset
    if drop_link_to:
        source["drop_link_to"] = drop_link_to
    if reply_to is not None:
        source["reply_to"] = reply_to
    if embed is not None:
        source["embed"] = lexjson.to_json(embed)
    if reply is not None:
        source["reply"] = lexjson.to_json(reply)
    return source


def profile_source(
    room_id: str,
    *,
    avatar: dict[str, Any] | None = None,
    banner: dict[str, Any] | None = None,
    pinned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``avatar``/``banner`` are ``{"mxc": <the Matrix image it was made
    from>, "blob": <blob reference, JSON form>}``. ``pinned`` is
    ``{"event_id": <the pinned Matrix event>, "ref": <strong reference to
    the post made from it>}``."""
    source: dict[str, Any] = {"kind": "matrix_profile", "v": 2 if pinned else 1, "room_id": room_id}
    if pinned is not None:
        source["pinned"] = pinned
    if avatar is not None:
        source["avatar"] = avatar
    if banner is not None:
        source["banner"] = banner
    return source


async def profile_record_from_room(
    synapse: SynapseClient, source: dict[str, Any], *, as_user_id: str
) -> dict[str, Any]:
    room_id = source["room_id"]
    name = await synapse.get_room_state(room_id, "m.room.name", as_user_id=as_user_id)
    topic = await synapse.get_room_state(room_id, "m.room.topic", as_user_id=as_user_id)
    name_value, topic_value = (name or {}).get("name"), (topic or {}).get("topic")
    avatar = lexjson.from_json(source["avatar"]["blob"]) if "avatar" in source else None
    banner = lexjson.from_json(source["banner"]["blob"]) if "banner" in source else None
    if source.get("v") == 1:
        return profile_record_v1(name_value, topic_value, avatar=avatar, banner=banner)
    return profile_record_v2(
        name_value, topic_value, avatar=avatar, banner=banner, pinned_post=dict(source["pinned"]["ref"])
    )


def register_matrix_sources(sources: RecordSources, synapse: SynapseClient, *, bot_mxid: str) -> None:
    """Teach ``sources`` to rebuild Matrix-backed records by asking Synapse.
    A failed request raises (the record is unavailable, not gone); only an
    event that is confirmed missing or redacted reports the record gone."""

    async def fetch_event(source: dict[str, Any]) -> dict[str, Any] | None:
        event = await synapse.get_event(source["room_id"], source["event_id"], as_user_id=bot_mxid)
        if event is None:
            # "Not found" is also what Synapse says when the bot simply
            # can't see the room any more (kicked, say). That must not read
            # as "every post here was deleted": only believe it while the
            # bot is demonstrably still a member -- this lookup itself
            # fails, and so raises, if it isn't.
            membership = await synapse.get_room_state(
                source["room_id"], "m.room.member", bot_mxid, as_user_id=bot_mxid
            )
            if (membership or {}).get("membership") != "join":
                raise RuntimeError(f"Bot is not joined to {source['room_id']}")
            return event
        content = event.get("content") or {}
        new_content = content.get("m.new_content")
        if (content.get("m.relates_to") or {}).get("rel_type") == "m.replace" and isinstance(new_content, dict):
            # The event a source points at can itself be an edit (an edited
            # record's source deliberately points at the edit rather than
            # the original -- see bridge.edit_bridge): a plain fetch never
            # bundles ``m.replace`` aggregations, and the ORIGINAL event's
            # own content never changes, so resolving it here is what keeps
            # a later self-heal rebuild (``Pds._rebuild``) from reverting an
            # edit back to stale, pre-edit content.
            event = {**event, "content": new_content}
        return event

    async def rebuild_post(source: dict[str, Any]) -> Any:
        if source.get("v") not in (1, 2, 3, 4, 5, 6):
            raise ValueError(f"Unknown matrix_post version {source.get('v')!r}")
        event = await fetch_event(source)
        if event is None:
            return None
        embed = lexjson.from_json(source["embed"]) if "embed" in source else None
        reply = lexjson.from_json(source["reply"]) if "reply" in source else None
        if source["v"] == 1:
            return post_record_v1(
                event, part=int(source.get("part", 0)), embed=embed, reply=reply, offset=int(source.get("offset", 0))
            )
        if source["v"] == 2:
            return post_record_v2(
                event,
                part=int(source.get("part", 0)),
                embed=embed,
                reply=reply,
                offset=int(source.get("offset", 0)),
                trailing=str(source["trailing"]),
            )
        if source["v"] == 6:
            return post_record_v6(
                event,
                part=int(source.get("part", 0)),
                embed=embed,
                reply=reply,
                offset=int(source.get("offset", 0)),
                drop_link_to=source.get("drop_link_to"),
                reply_to=dict(source["reply_to"]) if "reply_to" in source else None,
            )
        if source["v"] == 5:
            return post_record_v5(
                event,
                part=int(source.get("part", 0)),
                embed=embed,
                reply=reply,
                offset=int(source.get("offset", 0)),
                drop_link_to=source.get("drop_link_to"),
                reply_to=dict(source["reply_to"]),
            )
        version_record = post_record_v3 if source["v"] == 3 else post_record_v4
        return version_record(
            event,
            part=int(source.get("part", 0)),
            embed=embed,
            reply=reply,
            offset=int(source.get("offset", 0)),
            drop_link_to=source.get("drop_link_to"),
        )

    async def rebuild_repost_card(source: dict[str, Any]) -> Any:
        if source.get("v") not in (1, 2, 3, 4, 5, 6, 7):
            raise ValueError(f"Unknown matrix_repost_card version {source.get('v')!r}")
        event = await fetch_event(source)
        if event is None:
            return None
        if source["v"] in (2, 3, 4, 5, 6, 7):
            media = lexjson.from_json(source["media"]) if "media" in source else None
            build = {
                2: repost_card_record_v2, 3: repost_card_record_v3, 4: repost_card_record_v4,
                5: repost_card_record_v5, 6: repost_card_record_v6, 7: repost_card_record_v7,
            }[source["v"]]
            return build(event, media=media, link=source.get("link"))
        thumb = lexjson.from_json(source["thumb"]) if "thumb" in source else None
        return repost_card_record_v1(event, thumb=thumb, link=source.get("link"))

    async def rebuild_profile(source: dict[str, Any]) -> Any:
        if source.get("v") not in (1, 2):
            raise ValueError(f"Unknown matrix_profile version {source.get('v')!r}")
        return await profile_record_from_room(synapse, source, as_user_id=bot_mxid)

    sources.register("matrix_post", rebuild_post)
    sources.register("matrix_repost_card", rebuild_repost_card)
    sources.register("matrix_profile", rebuild_profile)
