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


# -- bundled into an app (widget_ui.export_bundle) ------------------------------------------------


def test_a_bundled_copy_names_only_its_own_files(tmp_path) -> None:
    from bridge.widget_export import main

    assert main([str(tmp_path)]) == 0
    index = (tmp_path / "index.html").read_text()
    names = re.findall(r'(?:src|href)="([^"]+)"', index)
    assert names and all(not n.startswith("/") and (tmp_path / n).is_file() for n in names)
    assert 'http-equiv="Content-Security-Policy"' in index and "/widget/" not in index
    script = next(f for f in (tmp_path / "page").glob("*.js") if f.name != "loader.js").read_text()
    assert "const BUNDLED = true;" in script and "set by export_bundle" not in script
    styles = next((tmp_path / "page").glob("[0-9a-f]*.css")).read_text()
    fonts = re.findall(r'url\("\.\./(font/[^"]+)"\)', styles)
    assert fonts and "/widget/font/" not in styles and all((tmp_path / f).is_file() for f in fonts)
    assert (tmp_path / "hls.js").is_file() and (tmp_path / "config.example.json").is_file()
    with pytest.raises(FileExistsError):
        main([str(tmp_path)])


def test_the_page_served_by_the_bridge_is_not_bundled(client) -> None:
    script = next(name for name in _files(client) if name.endswith(".js"))
    assert "const BUNDLED = false; // set by export_bundle" in client.get(f"/widget/page/{script}").text


def test_a_bundled_copy_may_call_the_api_from_elsewhere() -> None:
    from bridge.widget_ui import WidgetCors

    app = FastAPI()
    app.include_router(widget.router)
    app.add_middleware(WidgetCors)
    client = TestClient(app)
    asked = {"Origin": "https://app.example", "Access-Control-Request-Method": "POST",
             "Access-Control-Request-Headers": "authorization,content-type"}
    answer = client.options("/widget/api/session", headers=asked)
    assert answer.status_code == 200 and answer.headers["access-control-allow-origin"] == "*"
    # Chromium on the bridge's own network asks first (Private Network Access).
    private = client.options("/widget/api/session", headers={**asked, "Access-Control-Request-Private-Network": "true"})
    assert private.status_code == 200 and private.headers["access-control-allow-private-network"] == "true"
    assert "access-control-allow-origin" not in client.get("/widget", headers={"Origin": "https://app.example"}).headers


# -- the bridge's current page in a bundled copy (config.json "live") ---------------------------


def test_the_bridge_serves_its_current_page_as_a_bundled_copy_runs_it(client, tmp_path) -> None:
    from urllib.parse import urljoin

    from bridge.widget_export import main
    from bridge.widget_ui import API_MIN, API_VERSION, LOADER_MIN

    answer = client.get("/widget/bundle/manifest.json")
    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-cache"
    manifest = answer.json()
    assert manifest["loader_min"] == LOADER_MIN and (manifest["api"], manifest["api_min"]) == (API_VERSION, API_MIN)
    assert re.fullmatch(r"/widget/bundle/[0-9a-f]{16}\.js", manifest["js"])
    assert re.fullmatch(r"/widget/bundle/[0-9a-f]{16}\.css", manifest["css"])
    script, styles = client.get(manifest["js"]), client.get(manifest["css"])
    for kept in (script, styles):
        assert kept.status_code == 200 and kept.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert script.headers["content-type"].startswith("text/javascript")
    assert "const BUNDLED = true;" in script.text and "set by export_bundle" not in script.text
    fonts = re.findall(r'url\("(\.\./font/[^"]+)"\)', styles.text)
    assert fonts and "/widget/font/" not in styles.text
    font = urljoin("https://bridge.example.org" + manifest["css"], fonts[0]).removeprefix("https://bridge.example.org")
    assert font.startswith("/widget/font/") and client.get(font).status_code == 200
    # Just what an app ships, so a copy made now runs the same either way.
    assert main([str(tmp_path)]) == 0
    assert (tmp_path / "page" / manifest["js"].rpartition("/")[2]).read_text() == script.text
    assert (tmp_path / "page" / manifest["css"].rpartition("/")[2]).read_text() == styles.text
    current = next(name for name in _files(client) if name.endswith(".js"))
    for unknown in ("0123456789abcdef.js", current, "whatever", "manifest.txt"):
        assert client.get(f"/widget/bundle/{unknown}").status_code == 404


def test_a_bundled_copy_may_fetch_the_current_page_and_fonts_from_elsewhere() -> None:
    from bridge.widget_ui import WidgetCors

    app = FastAPI()
    app.include_router(widget.router)
    app.add_middleware(WidgetCors)
    client = TestClient(app)
    origin = {"Origin": "https://app.example.com"}
    manifest = client.get("/widget/bundle/manifest.json", headers=origin)
    assert manifest.headers.get_list("access-control-allow-origin") == ["*"]
    styles = client.get(manifest.json()["css"], headers=origin)
    assert styles.headers.get_list("access-control-allow-origin") == ["*"]
    font = re.search(r'url\("\.\./font/([^"]+)"\)', styles.text).group(1)
    assert client.get(f"/widget/font/{font}", headers=origin).headers.get_list("access-control-allow-origin") == ["*"]
    asked = client.options("/widget/bundle/manifest.json", headers={**origin, "Access-Control-Request-Method": "GET"})
    assert asked.status_code == 200 and asked.headers["access-control-allow-origin"] == "*"
    private = client.options("/widget/bundle/manifest.json", headers={
        **origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Private-Network": "true"})
    assert private.status_code == 200 and private.headers["access-control-allow-private-network"] == "true"
    page = client.get("/widget", headers=origin)
    assert "access-control-allow-origin" not in page.headers
    script = re.search(r"/widget/page/[0-9a-f]+\.js", page.text).group(0)
    assert "access-control-allow-origin" not in client.get(script, headers=origin).headers


def _policy(index: str) -> dict[str, list[str]]:
    import html

    content = html.unescape(re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', index).group(1))
    return {d.split()[0]: d.split()[1:] for d in content.split("; ")}


def test_a_bundled_copy_starts_through_its_loader(tmp_path) -> None:
    import json

    from bridge.widget_export import main

    assert main([str(tmp_path)]) == 0
    index = (tmp_path / "index.html").read_text()
    assert re.findall(r'<script src="([^"]+)"', index) == ["page/loader.js"]
    assert not re.search(r'(?:src|href)="page/[0-9a-f]+', index)
    loader = (tmp_path / "page" / "loader.js").read_text()
    [js] = [f.name for f in (tmp_path / "page").glob("*.js") if f.name != "loader.js"]
    [css] = [f.name for f in (tmp_path / "page").glob("[0-9a-f]*.css")]
    assert f'const BUNDLED_JS = "page/{js}";' in loader and f'const BUNDLED_CSS = "page/{css}";' in loader
    assert "const LIVE_ORIGINS = [];" in loader and "/*" not in loader.replace("/*UI_", "")
    policy = _policy(index)
    assert policy["script-src"][0] == "'self'" and len(policy["script-src"]) == 2
    assert policy["style-src"] == ["'self'", "'unsafe-inline'"] and policy["font-src"] == ["'self'", "data:"]
    assert policy["connect-src"] == ["*"]
    assert "live" not in json.loads((tmp_path / "config.example.json").read_text())
    assert "none were" in (tmp_path / "README.txt").read_text()


def test_a_bundled_copy_may_run_the_current_page_of_the_bridges_it_was_made_for(tmp_path, capsys) -> None:
    import json

    from bridge.widget_export import main

    assert main([str(tmp_path / "bad"), "--live", "http://bridge.example.org"]) == 2
    assert main([str(tmp_path / "bad"), "--live", "https://bridge.example.org/widget"]) == 2
    assert not (tmp_path / "bad").exists()
    out = tmp_path / "copy"
    assert main([str(out), "--live", "https://Bridge.example.org/", "--live", "https://bridge.example.com:8443"]) == 0
    origins = ["https://bridge.example.org", "https://bridge.example.com:8443"]
    policy = _policy((out / "index.html").read_text())
    for directive in ("script-src", "style-src", "font-src"):
        assert policy[directive][0] == "'self'" and policy[directive][1:3] == origins
    assert policy["connect-src"] == ["*"] and policy["default-src"] == ["'self'"]
    assert f"const LIVE_ORIGINS = {json.dumps(origins)};" in (out / "page" / "loader.js").read_text()
    example = json.loads((out / "config.example.json").read_text())
    assert [entry["url"] for entry in example["live"]] == origins and example["bridges"]
    readme = (out / "README.txt").read_text()
    assert '"live"' in readme and ", ".join(origins) in readme


def test_a_bundled_copy_is_made_with_the_standard_library_alone(tmp_path) -> None:
    """``python -m bridge.widget_export`` runs where none of the bridge's
    dependencies are installed (``-S``: no site-packages), and writes just
    what it writes with them."""
    import subprocess
    import sys
    from pathlib import Path

    from bridge.widget_export import main

    repo = Path(__file__).resolve().parent.parent
    code = ("import importlib.util, runpy, sys\n"
            "assert importlib.util.find_spec('fastapi') is None, 'site-packages were found'\n"
            "sys.path.insert(0, sys.argv.pop(1))\n"
            "runpy.run_module('bridge.widget_export', run_name='__main__')\n")
    live = ["--live", "https://bridge.example.org"]
    done = subprocess.run([sys.executable, "-S", "-E", "-c", code, str(repo), str(tmp_path / "plain"), *live],
                          cwd=repo, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert main([str(tmp_path / "full"), *live]) == 0
    plain = {p.relative_to(tmp_path / "plain"): p.read_bytes() for p in (tmp_path / "plain").rglob("*") if p.is_file()}
    full = {p.relative_to(tmp_path / "full"): p.read_bytes() for p in (tmp_path / "full").rglob("*") if p.is_file()}
    assert plain and plain == full


# What the loader does, run in a small fake page by node (widget_loader_harness.js).

_MANIFEST = {"loader_min": 1, "api": 1, "api_min": 1,
             "js": "/widget/bundle/0123456789abcdef.js", "css": "/widget/bundle/0123456789abcdef.css"}
_LIVE = {"live": [{"url": "https://bridge.example.org", "servers": ["example.org"]}]}
_LIVE_JS = "https://bridge.example.org" + _MANIFEST["js"]
_LIVE_CSS = "https://bridge.example.org" + _MANIFEST["css"]


@pytest.fixture(scope="module")
def run_loader(tmp_path_factory):
    import json
    import shutil
    import subprocess
    from pathlib import Path

    from bridge.widget_export import main

    node = shutil.which("node")
    if node is None:
        pytest.skip("node isn't installed")
    out = tmp_path_factory.mktemp("copy")
    assert main([str(out), "--live", "https://bridge.example.org"]) == 0
    harness = Path(__file__).parent / "widget_loader_harness.js"
    js = next(f.name for f in (out / "page").glob("*.js") if f.name != "loader.js")
    css = next(f.name for f in (out / "page").glob("[0-9a-f]*.css"))
    sealed = next(f.name for f in (out / "page").glob("sealed-*.css"))

    def run(**scenario):
        done = subprocess.run([node, str(harness), str(out / "page" / "loader.js"), json.dumps(scenario)],
                              capture_output=True, text=True, timeout=30, check=True)
        result = json.loads(done.stdout)
        result["bundled"] = result["scripts"] == [f"page/{js}"] and [s["href"] for s in result["styles"]][-1] == f"page/{css}"
        result["sealed"] = result["scripts"] == [f"page/{js}"] and [s["href"] for s in result["styles"]] == [f"page/{sealed}"]
        result["live"] = result["scripts"] == [_LIVE_JS] and result["styles"] == [{"href": _LIVE_CSS, "removed": False}]
        return result

    return run


def test_the_loader_uses_the_bundled_page_without_a_live_entry(run_loader) -> None:
    for config in (None, {}, {"bridges": [{"url": "https://bridge.example.org", "servers": ["example.org"]}]}):
        result = run_loader(user="@a:example.org", config=config)
        assert result["bundled"] and result["visible"] and result["fetches"] == ["config.json"]
    other = run_loader(user="@a:example.com", config=_LIVE, manifest=_MANIFEST)
    assert other["bundled"] and other["fetches"] == ["config.json"]
    anyone = run_loader(user="@a:example.org", config={"live": [{"url": "https://bridge.example.org", "servers": ["*"]}]},
                        manifest=_MANIFEST)
    assert anyone["bundled"] and anyone["fetches"] == ["config.json"]


def test_the_loader_runs_the_bridges_page_for_its_users(run_loader) -> None:
    result = run_loader(user="@a:Example.org", config=_LIVE, manifest=_MANIFEST)
    assert result["live"] and result["booted"] and result["visible"] and not result["reloaded"]
    assert result["fetches"] == ["config.json", "https://bridge.example.org/widget/bundle/manifest.json"]
    # The page's script runs once the page is all there.
    waiting = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, loading=True)
    assert waiting["live"] and waiting["booted"]


def test_the_loader_uses_only_the_bridges_it_was_made_for(run_loader) -> None:
    for url in ("https://other.example.com", "http://bridge.example.org", "not a url"):
        result = run_loader(user="@a:example.org", config={"live": [{"url": url, "servers": ["example.org"]}]},
                            manifest=_MANIFEST)
        assert result["bundled"] and result["fetches"] == ["config.json"], url


def test_the_loader_falls_back_when_the_bridge_doesnt_answer_in_time(run_loader) -> None:
    late = run_loader(user="@a:example.org", config=_LIVE, manifest="timeout")
    assert late["bundled"] and late["events"][-1].endswith(" at 3000")
    for manifest in ("fail", {**_MANIFEST, "loader_min": 2}, {**_MANIFEST, "js": "https://elsewhere.example.com/x.js"}, []):
        result = run_loader(user="@a:example.org", config=_LIVE, manifest=manifest)
        assert result["bundled"] and not result["reloaded"], manifest


def test_the_loader_falls_back_when_the_bridges_page_cant_load(run_loader) -> None:
    # The bridge's script never ran, so the bundled one is the only one that does.
    script = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, fail=["abcdef.js"])
    assert script["scripts"][0] == _LIVE_JS and script["scripts"][1].startswith("page/") and len(script["scripts"]) == 2
    assert script["styles"][0] == {"href": _LIVE_CSS, "removed": True} and script["styles"][1]["href"].startswith("page/")
    assert script["booted"] and script["visible"] and not script["reloaded"]
    styles = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, fail=["abcdef.css"])
    assert styles["bundled"] and styles["styles"][0]["removed"] and styles["visible"]
    # A failure that can't be remembered isn't risked.
    unremembered = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, noStorage=True)
    assert unremembered["bundled"] and unremembered["fetches"] == ["config.json"]


def test_the_loader_reloads_once_when_the_bridges_page_never_starts(run_loader) -> None:
    flag = {"widget-bundled-only https://bridge.example.org": "1"}
    hung = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, hang=["abcdef.js"])
    assert hung["reloaded"] and hung["reloadedAt"] == 8000 and hung["storage"] == flag
    broken = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, noBoot=["abcdef.js"])
    assert broken["reloaded"] and broken["reloadedAt"] == 0 and broken["storage"] == flag
    again = run_loader(user="@a:example.org", config=_LIVE, manifest=_MANIFEST, flagged=True)
    assert again["bundled"] and not again["reloaded"] and again["fetches"] == ["config.json"]


_HOST = {"origin": "https://app.example.org", "start": {"config": {}, "local": {"a": "1"}, "session": {}, "keys": {}}}


def test_a_sealed_copy_is_started_by_the_app_around_it(run_loader) -> None:
    result = run_loader(user="@a:example.org", sealed=True, host=_HOST)
    assert result["sealed"] and not result["reloaded"] and result["fetches"] == []
    assert result["posted"][0] == {"type": "haven.widget.ready", "key": "k1", "page": "p1", "to": "https://app.example.org"}
    assert result["local"] == {"a": "1"}
    # What the page keeps goes to the app, and nowhere else.
    assert [p for p in result["posted"] if p["type"] != "haven.widget.ready"] == [
        {"type": "haven.widget.store", "area": "local", "name": "b", "value": "2", "to": "port"},
        {"type": "haven.widget.store", "area": "local", "name": "b", "value": None, "to": "port"},
    ]


def test_a_sealed_copy_starts_without_an_answer(run_loader) -> None:
    result = run_loader(user="@a:example.org", sealed=True, host={**_HOST, "start": None})
    assert result["sealed"] and result["local"] == {} and result["forgets"]
    assert len(result["posted"]) > 10 and all(p["type"] == "haven.widget.ready" for p in result["posted"])


def test_a_sealed_copy_runs_only_a_bridges_page_that_can(run_loader) -> None:
    host = {**_HOST, "start": {**_HOST["start"], "config": _LIVE}}
    assert run_loader(user="@a:example.org", sealed=True, host=host, manifest={**_MANIFEST, "in_app": True})["live"]
    assert run_loader(user="@a:example.org", sealed=True, host=host, manifest=_MANIFEST)["sealed"]


def test_a_copy_on_the_apps_own_origin_runs_only_sealed(run_loader) -> None:
    for scenario in ({"config": {"sealed_only": True}}, {"config": None, "sameOriginParent": True}):
        result = run_loader(user="@a:example.org", **scenario)
        assert result["scripts"] == [] and result["visible"] and "app it belongs to" in result["text"], scenario
    # An app's scheme of its own is another origin already.
    assert run_loader(user="@a:example.org", config={"sealed_only": True}, protocol="haven-widget:")["bundled"]
