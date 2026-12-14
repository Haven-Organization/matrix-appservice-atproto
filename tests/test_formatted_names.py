import asyncio
from types import SimpleNamespace

from bridge.formatted_names import formatted_name_message_html
from bridge.previews import user_display
from bridge.synapse_client import SynapseError

EMOJI = '<img data-mx-emoticon src="mxc://example.org/abc" alt=":blobcat:" title=":blobcat:">'
EMOJI_OUT = '<img data-mx-emoticon height="32" src="mxc://example.org/abc" alt=":blobcat:" title=":blobcat:" />'


def html(body):
    return {"format": "org.matrix.custom.html", "formatted_body": body}


def test_keeps_custom_emoji_and_formatting_tags():
    out = formatted_name_message_html(html(f"<b>Yule</b>Broker {EMOJI} 🇵🇸"), "YuleBroker :blobcat: 🇵🇸")
    assert out == f"<b>Yule</b>Broker {EMOJI_OUT} 🇵🇸"


def test_escapes_text_and_title_falls_back_to_alt():
    out = formatted_name_message_html(
        html('A &amp; "B" \'C\' <img data-mx-emoticon src="mxc://example.org/abc" alt=":x:">'), "A & \"B\" 'C' :x:"
    )
    assert out == (
        'A &amp; &quot;B&quot; &#39;C&#39; '
        '<img data-mx-emoticon height="32" src="mxc://example.org/abc" alt=":x:" title=":x:" />'
    )


def test_other_images_become_alt_text_and_other_tags_are_dropped():
    out = formatted_name_message_html(html('<a href="https://x">Al</a><img src="https://x/y.png" alt="ice">'), "Alice")
    assert out == "Alice"
    # Attributes on a formatting tag aren't kept.
    assert formatted_name_message_html(html('<b style="color:red">Al</b>ice'), "Alice") == "<b>Al</b>ice"
    # An emoticon whose src isn't an mxc URI is just its alt.
    bad = '<img data-mx-emoticon src="https://x/y.png" alt=":x:">'
    assert formatted_name_message_html(html(f"A {bad}"), "A :x:") == "A :x:"


def test_whitespace_differences_are_allowed():
    assert formatted_name_message_html(html("  <i>Cat</i>\n  Person "), "Cat Person") == "  <i>Cat</i>\n  Person "


def test_rejects():
    assert formatted_name_message_html(html("<b>Mallory</b>"), "Alice") is None
    assert formatted_name_message_html({"format": "text/plain", "formatted_body": "Alice"}, "Alice") is None
    assert formatted_name_message_html(html("Alice"), None) is None
    assert formatted_name_message_html("Alice", "Alice") is None
    assert formatted_name_message_html(html("A" * 1025), "A" * 1025) is None
    eleven = " ".join([EMOJI] * 11)
    assert formatted_name_message_html(html(eleven), " ".join([":blobcat:"] * 11)) is None
    deep = "<span>" * 11 + "Alice" + "</span>" * 11
    assert formatted_name_message_html(html(deep), "Alice") is None
    assert formatted_name_message_html(html("<span>" * 10 + "Alice" + "</span>" * 10), "Alice") == "Alice"


class FakeSynapse:
    def __init__(self, members=None, profiles=None):
        self.members = members or {}
        self.profiles = profiles or {}

    async def get_room_state(self, room_id, event_type, state_key="", *, as_user_id):
        assert event_type == "m.room.member"
        return self.members.get((room_id, state_key))

    async def get_profile(self, user_id):
        if user_id not in self.profiles:
            raise SynapseError(404, "M_NOT_FOUND", "no profile")
        return self.profiles[user_id]


def _app(synapse, formatted=True):
    config = SimpleNamespace(
        appservice=SimpleNamespace(bot_localpart="bluesky"), synapse=SimpleNamespace(server_name="example.org"),
        bridge=SimpleNamespace(use_msc4589_formatted_displayname=formatted),
    )
    return SimpleNamespace(state=SimpleNamespace(config=config, synapse=synapse))


def test_header_pill_uses_the_authors_formatted_room_name():
    user = "@q:example.org"
    synapse = FakeSynapse(
        members={("!room:example.org", user): {
            "membership": "join", "displayname": "Q :blobcat:",
            "org.matrix.msc4589.formatted_displayname": html(f"<b>Q</b> {EMOJI}"),
        }},
        profiles={user: {"displayname": "Global Q"}},
    )
    name, pill = asyncio.run(user_display(_app(synapse), user, room_id="!room:example.org", content={}))
    assert name == "Q :blobcat:"
    assert pill == f'<a href="https://matrix.to/#/@q:example.org"><b>Q</b> {EMOJI_OUT}</a>'


def test_header_pill_prefers_the_posts_per_message_profile():
    synapse = FakeSynapse()
    content = {"com.beeper.per_message_profile": {
        "id": "@q:example.org", "displayname": "Q :blobcat:",
        "m.formatted_displayname": html(f"Q {EMOJI}"),
    }}
    name, pill = asyncio.run(user_display(_app(synapse), "@bluesky:example.org", room_id="!room:example.org", content=content))
    assert name == "Q :blobcat:"
    assert pill == f'<a href="https://matrix.to/#/@bluesky:example.org">Q {EMOJI_OUT}</a>'


def test_header_pill_falls_back_to_the_escaped_plain_name():
    user = "@q:example.org"
    synapse = FakeSynapse(members={("!room:example.org", user): {
        "displayname": "Q <3", "org.matrix.msc4589.formatted_displayname": html("<b>Someone else</b>"),
    }})
    name, pill = asyncio.run(user_display(_app(synapse), user, room_id="!room:example.org"))
    assert (name, pill) == ("Q <3", '<a href="https://matrix.to/#/@q:example.org">Q &lt;3</a>')


def test_header_pill_keeps_the_plain_name_with_the_setting_off():
    user = "@q:example.org"
    synapse = FakeSynapse(members={("!room:example.org", user): {
        "displayname": "Q :blobcat:", "org.matrix.msc4589.formatted_displayname": html(f"Q {EMOJI}"),
    }})
    name, pill = asyncio.run(user_display(_app(synapse, formatted=False), user, room_id="!room:example.org"))
    assert (name, pill) == ("Q :blobcat:", '<a href="https://matrix.to/#/@q:example.org">Q :blobcat:</a>')
