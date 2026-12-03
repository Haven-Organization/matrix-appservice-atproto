"""The widget's page and its files (bridge.widget_ui.Page)."""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bridge import widget


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(widget.router)
    return TestClient(app)


def _files(client):
    page = client.get("/widget")
    assert page.headers["cache-control"].startswith("no-store") and len(page.content) < 10_000
    return re.findall(r"/widget/page/([0-9a-f]+\.(?:css|js))", page.text)


def test_the_page_names_its_files_and_they_are_kept(client) -> None:
    files = set(_files(client))
    assert sorted(name.rpartition(".")[2] for name in files) == ["css", "js"]
    for name in files:
        answer = client.get(f"/widget/page/{name}")
        assert answer.status_code == 200 and "immutable" in answer.headers["cache-control"]
        assert answer.headers["content-encoding"] == "gzip" and "/*UI_" not in answer.text
        plain = client.get(f"/widget/page/{name}", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers and plain.text == answer.text


def test_a_page_from_before_an_update_still_gets_its_files(client) -> None:
    current = next(name for name in _files(client) if name.endswith(".js"))
    old = client.get("/widget/page/0123456789abcdef.js")
    assert old.text == client.get(f"/widget/page/{current}").text and old.headers["cache-control"] == "no-store"
    assert client.get("/widget/page/whatever.txt").status_code == 404
    assert client.get("/widget/page/whatever").status_code == 404


def test_the_files_are_named_after_their_content() -> None:
    from bridge.widget_ui import Page

    html = "<style>\na{}</style><body>\n<script>\n%s</script>\n</body>"
    assert Page(html % "one").js != Page(html % "two").js
    assert Page(html % "one").css == Page(html % "two").css

def test_only_the_pages_own_scripts_run(client) -> None:
    import base64
    import hashlib

    page = client.get("/widget")
    policy = page.headers["content-security-policy"]
    [inline] = re.findall(r"<script>(.*?)</script>", page.text, re.DOTALL)
    digest = base64.b64encode(hashlib.sha256(inline.encode()).digest()).decode()
    assert f"script-src 'self' 'sha256-{digest}';" in policy and "default-src 'none'" in policy
    assert not re.search(r"\son\w+=", page.text)


def test_the_sidebar_shows_before_the_script_has_loaded(client) -> None:
    page = client.get("/widget").text
    nav = re.search(r'<div id="sidebar-nav">(.*?)</div>', page, re.DOTALL).group(1)
    assert re.findall(r'<span class="label">([^<]+)</span>', nav) == ["Home", "Profile", "Settings"]
    assert nav.count("<path d=") >= 3 and nav.count(' class="nav-item active"') == 1
