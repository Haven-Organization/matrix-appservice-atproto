"""What an MSC4501 record in a Profile Room is: a plain repost, a quote, a
cross-posted reply, or none of those, and what its poster wrote.

MSC4501 clients post these as ``m.room.message`` events carrying
``org.matrix.msc4501.social.relates_to``. Their ``body`` is written for
clients that don't know MSC4501 ("commentary, then 🔁 reposted X's post:,
a quote of it and its link", or "⤵️ Reply to X's post:, the reply, the
link"), so it is never what gets published when the record says what its
poster wrote in ``social.body``. The sibling bridges classify records the
same way.

- Plain repost (rel_type repost): ``content_inline`` is true (the event is
  a copy of the original: its media is the original's, its ``social.body``
  the original's words), or ``social.body`` and ``social.formatted_body``
  are both empty (``relates_to.content`` is then the original), or (older
  events) the body is only a permalink to the original. Nothing of the
  poster's own.
- Quote (rel_type repost, not plain): the caption is ``social.body``
  (``social.formatted_body`` for HTML). Without it: a media-only quote
  (the body is the file name, so no caption) or an older event whose body
  is the commentary, perhaps followed by the permalink.
- Cross-posted reply (rel_type reply): ``social.body``, else the body. It
  is a feed copy of a reply the client also sends in the original's thread.

In a quote or a reply, the event's own media is the poster's attachment.

``classify`` is part of the frozen converters that use it (``post_record_v6``
and ``repost_card_record_v5`` in ``bridge.matrix_records``): any change to
what it returns for an existing event changes those records, so a different
reading needs new converter versions and a new function here. This module
imports nothing else of the bridge, so the converters can use it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

RELATES_TO_FIELD = "org.matrix.msc4501.social.relates_to"
REPOST_REL_TYPE = "org.matrix.msc4501.social.repost"
REPLY_REL_TYPE = "org.matrix.msc4501.social.reply"
SOCIAL_BODY_FIELD = "org.matrix.msc4501.social.body"
SOCIAL_FORMATTED_BODY_FIELD = "org.matrix.msc4501.social.formatted_body"

PLAIN = "plain"
QUOTE = "quote"
REPLY = "reply"

_MEDIA_MSGTYPES = ("m.image", "m.video", "m.audio", "m.file")
_PERMALINK_RE = re.compile(r"(?:https://matrix\.to/#/|matrix:)\S+")


@dataclass(frozen=True)
class Record:
    kind: str  # "plain" | "quote" | "reply" | "none"
    text: str = ""  # what the poster wrote (plain text)
    html: str = ""  # the same as HTML, if the record has it
    own_media: bool = False  # the event's media is the poster's attachment
    relation: dict[str, Any] | None = None


NONE = Record("none")


def relation_of(content: dict[str, Any]) -> dict[str, Any] | None:
    """The record's repost or reply relation, if it has a usable one."""
    relation = content.get(RELATES_TO_FIELD) if isinstance(content, dict) else None
    if (
        not isinstance(relation, dict)
        or relation.get("rel_type") not in (REPOST_REL_TYPE, REPLY_REL_TYPE)
        or not isinstance(relation.get("event_id"), str)
        or not relation["event_id"]
    ):
        return None
    return relation


def _has_media(content: dict[str, Any]) -> bool:
    return content.get("msgtype") in _MEDIA_MSGTYPES and bool(content.get("url") or content.get("file"))


def is_bare_name(content: dict[str, Any]) -> bool:
    """A media event whose body is only its file name: no caption."""
    filename = content.get("filename")
    return content.get("msgtype") in _MEDIA_MSGTYPES and (not filename or filename == content.get("body"))


def is_permalink_to(text: str, relation: dict[str, Any]) -> bool:
    """Whether ``text`` is just a matrix.to or matrix: link to the
    relation's event."""
    text = text.strip()
    if not text or _PERMALINK_RE.fullmatch(text) is None:
        return False
    event_id = str(relation.get("event_id") or "")
    return bool(event_id) and event_id.lstrip("$") in unquote(text)


def _formatted(content: dict[str, Any]) -> str:
    formatted = content.get("formatted_body")
    return formatted if content.get("format") == "org.matrix.custom.html" and isinstance(formatted, str) else ""


def _without_trailing_permalink(text: str, relation: dict[str, Any]) -> str:
    lines = text.rstrip().split("\n")
    if lines and is_permalink_to(lines[-1], relation):
        lines.pop()
    return "\n".join(lines).strip()


def classify(content: dict[str, Any]) -> Record:
    """What the record with this content is (``NONE`` for anything else)."""
    relation = relation_of(content)
    if relation is None:
        return NONE
    has_social = isinstance(content.get(SOCIAL_BODY_FIELD), str)
    social_text = str(content.get(SOCIAL_BODY_FIELD) or "").strip() if has_social else ""
    social_html = content.get(SOCIAL_FORMATTED_BODY_FIELD)
    social_html = social_html.strip() if isinstance(social_html, str) else ""
    body = content.get("body") if isinstance(content.get("body"), str) else ""
    own_media = _has_media(content)

    if relation["rel_type"] == REPLY_REL_TYPE:
        if has_social:
            return Record(REPLY, social_text, social_html if social_text else "", own_media, relation)
        if is_bare_name(content):
            return Record(REPLY, "", "", own_media, relation)
        return Record(REPLY, body.strip(), _formatted(content), own_media, relation)

    if (
        relation.get("content_inline") is True
        or (has_social and social_text == "" and content.get(SOCIAL_FORMATTED_BODY_FIELD) == "")
        or is_permalink_to(body, relation)
    ):
        return Record(PLAIN, relation=relation)
    if has_social:
        return Record(QUOTE, social_text, social_html if social_text else "", own_media, relation)
    if is_bare_name(content):
        return Record(QUOTE, "", "", own_media, relation)  # a media-only quote
    text = _without_trailing_permalink(body, relation)
    rich = _formatted(content) if text == body.strip() else ""
    return Record(QUOTE, text, rich, own_media, relation)


def words_view(event: dict[str, Any]) -> dict[str, Any] | None:
    """For a quote or a cross-posted reply: the event as a text message
    saying only what its poster wrote (``classify``), its HTML as the
    formatted body. ``None`` for anything else."""
    record = classify(event.get("content") or {})
    if record.kind not in (QUOTE, REPLY):
        return None
    content: dict[str, Any] = {"msgtype": "m.text", "body": record.text}
    if record.text and record.html:
        content["format"] = "org.matrix.custom.html"
        content["formatted_body"] = record.html
    return {**event, "content": content}
