"""A Matrix user's formatted display name (draft MSC4589) as message HTML,
for the author link in the header lines the bridge writes ("🔁 reposted
X's post:", "⤵️ Reply to X's post:"). Haven writes the same line from the
same name, so both read alike.

The name comes from the post's per-message profile (MSC4144) when it has a
display name of its own, else from the author's membership in the post's
room, else from their global profile. Its formatted form is only used if
its text is the plain name, whitespace aside; otherwise the plain name is
written as before. Bluesky names have no custom emoji, so this only
changes anything for Matrix users (local users, a sibling bridge's ghosts)
whose name carries one.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any

FORMATTED_DISPLAYNAME_FIELDS = ("org.matrix.msc4589.formatted_displayname", "m.formatted_displayname")
PER_MESSAGE_PROFILE_FIELDS = ("com.beeper.per_message_profile", "m.per_message_profile")
_HTML_FORMAT = "org.matrix.custom.html"
_MAX_BYTES = 1024
_MAX_IMAGES = 10
_MAX_DEPTH = 10
_FORMAT_TAGS = frozenset({"b", "strong", "i", "em", "u", "s", "del"})
_VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})
_MXC_URI = re.compile(r"^mxc://[A-Za-z0-9.\-:\[\]]{1,255}/[A-Za-z0-9_-]{1,255}$")


def escape_message_html(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        .replace('"', "&quot;").replace("'", "&#39;")
    )


def _normalize(name: str) -> str:
    return re.sub(r"\s+", " ", name).strip()


def raw_formatted_name(content: dict[str, Any] | None) -> Any:
    """The raw formatted name object in a member event's content or a
    profile, under either key."""
    if not isinstance(content, dict):
        return None
    for field in FORMATTED_DISPLAYNAME_FIELDS:
        if content.get(field) is not None:
            return content[field]
    return None


class _Writer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.html: list[str] = []
        self.text: list[str] = []
        self.images = 0
        self.too_deep = False
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self._image(dict(attrs))
            return
        if tag in _VOID_TAGS:
            return
        self.stack.append(tag)
        if len(self.stack) > _MAX_DEPTH:
            self.too_deep = True
        if tag in _FORMAT_TAGS:
            self.html.append(f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self._image(dict(attrs))
        elif tag not in _VOID_TAGS:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self.stack:
            return
        while self.stack:
            open_tag = self.stack.pop()
            if open_tag in _FORMAT_TAGS:
                self.html.append(f"</{open_tag}>")
            if open_tag == tag:
                break

    def handle_data(self, data: str) -> None:
        self.text.append(data)
        self.html.append(escape_message_html(data))

    def _image(self, attrs: dict[str, str | None]) -> None:
        self.images += 1
        alt = attrs.get("alt") or ""
        self.text.append(alt)
        src = attrs.get("src") or ""
        if "data-mx-emoticon" in attrs and _MXC_URI.match(src):
            title = attrs.get("title") or alt
            self.html.append(
                f'<img data-mx-emoticon height="32" src="{escape_message_html(src)}" '
                f'alt="{escape_message_html(alt)}" title="{escape_message_html(title)}" />'
            )
        else:
            self.html.append(escape_message_html(alt))

    def finish(self) -> str:
        self.close()
        while self.stack:
            open_tag = self.stack.pop()
            if open_tag in _FORMAT_TAGS:
                self.html.append(f"</{open_tag}>")
        return "".join(self.html)


def formatted_name_message_html(raw: Any, plain: str | None) -> str | None:
    """The formatted name ``raw`` as message HTML standing for ``plain``:
    only b, strong, i, em, u, s and del (bare) and custom emoji images,
    everything else as escaped text. ``None`` if it isn't a valid
    formatted name or its text isn't ``plain``, whitespace aside."""
    if not plain or not isinstance(raw, dict):
        return None
    body = raw.get("formatted_body")
    if raw.get("format") != _HTML_FORMAT or not isinstance(body, str) or not body:
        return None
    if len(body.encode("utf-8")) > _MAX_BYTES:
        return None
    writer = _Writer()
    writer.feed(body)
    html = writer.finish()
    if writer.too_deep or writer.images > _MAX_IMAGES:
        return None
    if _normalize("".join(writer.text)) != _normalize(plain):
        return None
    return html


def per_message_profile(content: dict[str, Any] | None) -> dict[str, Any] | None:
    """A post's MSC4144 per-message profile, if it gives a display name."""
    if not isinstance(content, dict):
        return None
    for field in PER_MESSAGE_PROFILE_FIELDS:
        profile = content.get(field)
        if isinstance(profile, dict) and isinstance(profile.get("displayname"), str) and profile["displayname"].strip():
            return profile
    return None
