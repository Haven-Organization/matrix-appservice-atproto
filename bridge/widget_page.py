"""The widget's page (``GET /widget``): one HTML document, whose CSS and
script are served as files of their own by ``bridge.widget``.

Its shell, components, styles and helpers are ``bridge.widget_ui``, the
same files as in the sibling bridges, so the three widgets look and behave
alike; only the accent color (blue here) and the sections that depend on
the network differ. It imports only the standard library, so that
``bridge.widget_export`` runs without the bridge's dependencies.
"""

from pathlib import Path

from bridge.widget_ui import Page, build_page

# hls.js (Apache-2.0), which plays Bluesky's videos: served at /widget/hls.js
# and shipped with a bundled copy.
HLS_VERSION = "1.7.4"
HLS_FILE = Path(__file__).parent / "widget_vendor" / f"hls-{HLS_VERSION}.min.js"
_DIRECT_FILE = Path(__file__).parent / "widget_direct.js"

PAGE = Page(build_page(r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bluesky</title>
<link rel="icon" href="/widget/icon">
<style>
/*UI_CSS*/
  /* Bluesky: blue where Haven is green. */
  :root { --accent: #1083fe; --accent-hover: #0472e6; --accent-pressed: #0464c9; --accent-subtle: #e3f0ff; --accent-line: #a3cfff; }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) { --accent: #4187eb; --accent-hover: #5e99f0; --accent-pressed: #7aacf4; --accent-subtle: #001e6f; --accent-line: #062d80; }
  }
  :root[data-theme="dark"] { --accent: #4187eb; --accent-hover: #5e99f0; --accent-pressed: #7aacf4; --accent-subtle: #001e6f; --accent-line: #062d80; }
</style>
</head>
<body>
  <div id="shell">
    <nav id="sidebar"><div id="sidebar-nav"></div></nav>
    <main id="content"><div id="app"></div></main>
  </div>
  <div id="toast" class="toast" role="status"></div>
  <button id="scroll-top-btn" class="round-btn scroll-top-btn" type="button" title="Scroll to top" aria-label="Scroll to top"></button>
  <button id="mobile-menu-btn" class="round-btn mobile-menu-btn" type="button" title="Menu" aria-label="Menu"></button>

<script>
(function () {
  "use strict";
  const params = pageParams();
  const widgetId = params.get("widgetId") || "";
  const theme = params.get("theme") || "";
  if (theme.indexOf("dark") !== -1) document.documentElement.setAttribute("data-theme", "dark");
  else if (theme.indexOf("light") !== -1) document.documentElement.setAttribute("data-theme", "light");

  // Which bridge this is, as server well-knowns and manifests name it.
  const BRIDGE_KIND = "atproto";

/*UI_JS*/

/*DIRECT_JS*/

  const NAVIGATE_CAPABILITY = "org.matrix.msc2931.navigate";
  let reqCounter = 0;
  const pending = {};

  onClient((event) => {
    const msg = event.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.widgetId && widgetId && msg.widgetId !== widgetId) return;
    if (widgetHost.handle(msg)) return;

    if (msg.api === "fromWidget" && msg.requestId && pending[msg.requestId] && "response" in msg) {
      const resolve = pending[msg.requestId];
      delete pending[msg.requestId];
      resolve(msg.response);
      return;
    }
    if (msg.api === "toWidget" && msg.action === "capabilities") {
      toClient(Object.assign({}, msg, { response: { capabilities: widgetHost.capabilities([NAVIGATE_CAPABILITY]) } }));
      return;
    }
    if (msg.api === "toWidget" && msg.action === "openid_credentials") {
      toClient(Object.assign({}, msg, { response: {} }));
      if (openIdResolve) {
        const resolve = openIdResolve;
        openIdResolve = null;
        resolve(msg.data);
      }
      return;
    }
    if (msg.api === "toWidget" && msg.requestId) {
      toClient(Object.assign({}, msg, { response: {} }));
    }
  });

  function sendFromWidget(action, data, timeoutMs) {
    return new Promise((resolve) => {
      const requestId = "req-" + (reqCounter++) + "-" + Date.now();
      let settled = false;
      pending[requestId] = (response) => {
        if (settled) return;
        settled = true;
        resolve(response);
      };
      toClient({ api: "fromWidget", widgetId, requestId, action, data: data || {} });
      if (timeoutMs) {
        setTimeout(() => {
          if (settled) return;
          settled = true;
          delete pending[requestId];
          resolve(null);
        }, timeoutMs);
      }
    });
  }

  function navigateViaWidgetApi(uri) {
    return sendFromWidget(NAVIGATE_CAPABILITY, { uri }, 2000);
  }

  document.addEventListener("click", (e) => {
    const anchor = e.target.closest('a[href^="https://matrix.to/#"]');
    if (!anchor) return;
    e.preventDefault();
    const uri = anchor.href;
    navigateViaWidgetApi(uri).then((response) => {
      if (!response || response.error) window.open(uri, "_blank", "noopener");
    });
  });

  let openIdResolve = null;

  async function getOpenIdToken() {
    const first = await sendFromWidget("get_openid", {}, 15000);
    if (first === null) throw new Error("Timed out waiting for the client to respond. Try Cancel below, or closing and reopening this widget.");
    if (first.state === "allowed") return first;
    if (first.state === "blocked") throw new Error("This client denied the identity request.");
    return new Promise((resolve, reject) => {
      openIdResolve = resolve;
      setTimeout(() => {
        if (openIdResolve) { openIdResolve = null; reject(new Error("Timed out waiting for approval.")); }
      }, 60000);
    });
  }

  sendFromWidget("content_loaded", {});
  widgetHost.attach(sendFromWidget);


  let sessionId = null;
  // Someone of another homeserver without a grant here: the bridge loads
  // nothing for them, so only these are asked of it.
  let outsider = false;
  const FOR_OUTSIDERS = /^\/widget\/api\/(session|context|ping|my_avatar$|prefs$|direct_login\/)/;

  async function establishSession() {
    const creds = await getOpenIdToken();
    const session = await api("/widget/api/session", {
      method: "POST",
      body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
    });
    if (tooOld(session) || !acceptSession(session)) throw new Error(NO_BRIDGE);
    sessionId = session.session_id; outsider = !!session.outsider;
  }

  // A session with the bridge the user's own homeserver lists (ui.js
  // homeBridgeOf), which then answers everything this page asks; null, and
  // this bridge kept, if there is none or it won't have them.
  async function signInAtHome(creds) {
    const base = await homeBridgeOf(creds.matrix_server_name);
    if (!base) return null;
    const before = bridge.base;
    bridge.base = base;
    try {
      const session = await api("/widget/api/session", {
        method: "POST",
        body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
      });
      if (!session.outsider && speaksOurApi(session)) return session;
    } catch (e) {}
    bridge.base = before;
    return null;
  }

  // A bundled copy older than its bridge has to do without it.
  function tooOld(session) {
    if (!(session.api_min > WIDGET_API)) return false;
    bridge.absent = true;
    bridge.why = "old";
    sessionId = null;
    return true;
  }

  let sessionRefreshPromise = null;
  function refreshSession() {
    if (!sessionRefreshPromise) {
      sessionRefreshPromise = establishSession().finally(() => { sessionRefreshPromise = null; });
    }
    return sessionRefreshPromise;
  }

  // Requests made before sign-in finishes wait for it, so the page can be
  // drawn meanwhile. Set by start().
  let signIn = null;

  async function api(path, opts, _isRetry) {
    opts = opts || {};
    if (!sessionId && signIn && path !== "/widget/api/session") await signIn.done;
    if (bridge.absent) throw new Error(NO_BRIDGE);
    if (outsider && !FOR_OUTSIDERS.test(path)) throw new Error("That needs a profile.");
    const headers = Object.assign(opts.raw ? {} : { "Content-Type": "application/json" }, opts.headers || {});
    if (sessionId) headers["Authorization"] = "Bearer " + sessionId;
    const body = opts.raw ? opts.raw : (opts.body ? JSON.stringify(opts.body) : undefined);
    const res = await fetch(bridge.url(path), { method: opts.method || "GET", headers, body });
    if (res.status === 401 && !_isRetry && path !== "/widget/api/session") {
      try {
        await refreshSession();
        return api(path, opts, true);
      } catch (e) {  }
    }
    let data = {};
    try { data = await res.json(); } catch (e) {}
    if (!res.ok) throw Object.assign(new Error(errorMessage(data, res.status)), { status: res.status });
    // What the bot says of it, after any "Done."
    if (Array.isArray(data.messages)) setTimeout(() => toast(data.messages.join("\n\n"), true), 50);
    return data;
  }

  function errorMessage(data, status) {
    const detail = data && data.detail;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail) && detail.length) {
      return detail.map((d) => (d && typeof d === "object" && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
    }
    if (detail && typeof detail === "object") {
      if (typeof detail.message === "string" && detail.message) return detail.message;
      try { return JSON.stringify(detail); } catch (e) {}
    }
    return "Request failed (" + status + ")";
  }

  // -- where posts come from: Bluesky itself if the user allows it, or else the bridge --

  const SOURCES = ["public.api.bsky.app"];
  const permission = sourcePermission("bluesky-bridge-sources", "Load posts straight from Bluesky?",
    () => "Posts, threads and profiles come from the server below. Loaded straight from there, it sees your IP address, as Bluesky's media servers already do for pictures and videos. " + (outsider ? "They can't be shown here otherwise." : "Otherwise this bridge's server loads them for you."),
    () => outsider ? "Don't load" : "Use this server");

  // The bridge is asked if the user would rather, or Bluesky couldn't be.
  async function fromBluesky(load, viaBridge) {
    // What is asked depends on who they are.
    if (permission.choice(SOURCES) === null && !sessionId && signIn) await signIn.done.catch(() => {});
    const allowed = await permission.ask(SOURCES);
    if (!sessionId && signIn && !allowed) await signIn.done.catch(() => {});
    if (!allowed && outsider) throw new Error("Posts load straight from Bluesky. Allow that in Settings to see them.");
    if (!allowed) return viaBridge();
    try { return await load(); } catch (e) { if (outsider) throw e; return viaBridge(); }
  }

  // Which of posts are in Matrix isn't waited for: each card is told
  // (renderPostCard) if its post turns out to be.
  // Only for those signed in to the bridge: a post's Matrix copy is theirs
  // to act on, never shown to anyone else (the bridge refuses them anyway).
  function lookUpInMatrix(posts) {
    if (!posts.length || outsider || bridge.absent) return;
    const answer = api("/widget/api/known/posts", { method: "POST", body: { uris: posts.map((p) => p.uri) } })
      .then((data) => data.known, () => ({}));
    posts.forEach((post) => {
      post.lookup = answer.then((known) => {
        const found = known[post.uri];
        if (found) Object.assign(post, { already_imported: true, matrix_room_id: found.room_id, matrix_event_id: found.event_id });
        return !!found;
      });
    });
  }
  function loadTimeline(feed, cursor) {
    const viaBridge = () => api("/widget/api/browse/timeline?feed=" + encodeURIComponent(feed) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""));
    if (feed === "following") {
      // Whom the account the buttons act as follows: asked of its PDS.
      const login = actingRemote();
      if (!login) return viaBridge(); // asked as the user
      return onPds.timeline(login, cursor).then((data) => { lookUpInMatrix(data.posts); return data; });
    }
    return fromBluesky(async () => {
      const data = await direct.timeline(feed, cursor);
      lookUpInMatrix(data.posts);
      return data;
    }, viaBridge);
  }
  function loadThread(uri) {
    return fromBluesky(async () => {
      const data = await direct.thread(uri);
      lookUpInMatrix(data.ancestors.concat([data.post], data.replies, data.replies.map((r) => r.op_reply)).filter(Boolean));
      return data;
    }, () => api("/widget/api/browse/thread?uri=" + encodeURIComponent(uri)));
  }
  function loadProfilePosts(actor, cursor) {
    return fromBluesky(async () => {
      const data = await direct.profilePosts(actor, cursor);
      lookUpInMatrix(data.posts);
      return data;
    }, () => api("/widget/api/browse/profile/posts?actor=" + encodeURIComponent(actor) + (cursor ? "&cursor=" + encodeURIComponent(cursor) : "")));
  }
  function loadProfile(actor) {
    return fromBluesky(async () => {
      const profile = await direct.profile(actor.trim().replace(/^@/, ""));
      return Object.assign(profile, await api("/widget/api/known/account?did=" + encodeURIComponent(profile.did)).catch((e) => { if (!outsider) throw e; return {}; }));
    }, () => api("/widget/api/browse/profile?actor=" + encodeURIComponent(actor)));
  }
  function loadSearch(q) {
    const viaBridge = (accountsToo) => api("/widget/api/browse/search?q=" + encodeURIComponent(q) + (accountsToo ? "" : "&accounts_too=false"));
    return fromBluesky(async () => {
      const none = { posts: [], posts_need_profile: true };
      const [accounts, found] = await Promise.all([direct.accounts(q), known().has_profile ? viaBridge(false) : none]);
      return Object.assign({}, found, { accounts: accounts });
    }, () => viaBridge(true));
  }
  function loadFeedCatalog(feed) {
    const viaBridge = () => api("/widget/api/browse/feeds");
    // Following isn't asked about, so neither is what it could be switched to.
    if (feed === "following" && permission.choice(SOURCES) === null) return viaBridge();
    return fromBluesky(async () => ({
      builtin: [
        { id: "following", label: "Following", available: known().has_profile !== false },
        { id: "discover", label: "Discover", available: true },
      ],
      suggested: await direct.suggestedFeeds(),
    }), viaBridge);
  }
  function loadFeedInfo(reference) {
    return fromBluesky(() => direct.feedInfo(reference), () => api("/widget/api/browse/feed_info?feed=" + encodeURIComponent(reference)));
  }

  async function doAction(path, body, busyBtn) {
    if (busyBtn) busyBtn.disabled = true;
    try {
      await api(path, { method: "POST", body: body || {} });
      toast("Done.", true);
      await loadContext();
    } catch (e) {
      toast(e.message, false);
    } finally {
      if (busyBtn) busyBtn.disabled = false;
    }
  }

  function matrixToUrl(roomId, eventId) {
    let url = "https://matrix.to/#/" + encodeURIComponent(roomId);
    if (eventId) url += "/" + encodeURIComponent(eventId);
    return url;
  }

  let ctx = null;
  // Until ctx arrives, the parts of the last visit's that the page is drawn with.
  const HINTS_STORAGE_KEY = "bluesky-bridge-hints";
  const hints = recall(HINTS_STORAGE_KEY);
  function known() { return ctx || hints; }

  const NO_BRIDGE = "That needs a Bluesky bridge, and there's none for your homeserver here.";
  // What the bridge would say of someone it doesn't serve, said by the page
  // itself where there is no bridge.
  function localContext() {
    const user = userFromAddress(params);
    const localpart = user.slice(1, user.indexOf(":")), server = user.slice(user.indexOf(":") + 1);
    const label = localpart.toLowerCase().replace(/[^a-z0-9-]+/g, "-").replace(/^-+|-+$/g, "");
    return {
      matrix_user_id: user, is_admin: false, has_profile: false, has_profile_room: false, can_import: false,
      profile: { access: "none", handle: user ? "@" + label + "." + server : "", problem: null, custom: false, display_name: localpart },
      own_handle: null, identities: [], max_identities: 0, handle_example: "", domain: "", backfill_default_count: 0, command_prefix: "]",
      no_bridge: bridge.why || "none",
    };
  }
  function rememberHints() {
    remember(HINTS_STORAGE_KEY, { is_admin: ctx.is_admin, has_profile: ctx.has_profile, can_import: ctx.can_import });
  }
  const NAV_ITEMS = [
    { id: "home", label: "Home", icon: "public" },
    { id: "profile", label: "Profile", icon: "user-profile-solid" },
    { id: "settings", label: "Settings", icon: "settings" },
    { id: "admin", label: "Admin", icon: "admin" },
  ];
  let currentTab = "home";
  // A profile or thread drilled into from any tab; "Back" returns to the tab.
  let profileView = null;
  let threadView = null;
  // The "New identity" page, drawn over the tab like those two.
  let createIdentityView = false;
  let adminSubTab = "access";
  let settingsSubTab = "general";
  let mobileMenuOpen = false;

  // -- identity (sidebar card) ----------------------------------------------------

  let identityState = { profile: null };

  // Asks Bluesky, so nothing waits for it: until it answers, the sidebar
  // shows the handle.
  async function loadIdentityState() {
    if (!ctx.has_profile) { identityState = { profile: null }; return; }
    try { identityState.profile = await api("/widget/api/profile"); } catch (e) { return; }
    renderSidebar();
  }

  function clearOverlays() {
    profileView = null; threadView = null; createIdentityView = false;
  }

  function identities() { return (ctx && ctx.identities) || []; }

  // Admins may have any number, as the command allows.
  function canCreateMore() {
    return ctx.has_profile && (ctx.is_admin || identities().length < ctx.max_identities);
  }

  // Who the post buttons act as: an identity of the bridge's, or the user's
  // own account. Click for the others, and for adding one.
  function renderIdentityCard(bar) {
    if (!ctx) return;
    const remote = actingRemote();
    if (remote) {
      const p = remoteProfile(remote);
      bar.appendChild(identityCard(avatarEl(p.avatar, p.name), p.name, p.handle, openAccounts));
      return;
    }
    if (!ctx.has_profile) {
      bar.appendChild(identityCard(icon("plus"), ctx.profile.access === "eligible" ? "Create profile" : "Sign in", "", openAccounts));
      return;
    }
    const p = identityState.profile || {};
    const name = p.display_name || p.handle || ctx.own_handle || "";
    bar.appendChild(identityCard(avatarEl(p.avatar_url, name), name || "\u2026", "@" + (p.handle || ctx.own_handle || ""), openAccounts));
  }

  function switchIdentity(i, btn) {
    if (btn) btn.disabled = true;
    return api("/widget/api/identities/switch", { method: "POST", body: { identity: String(i.number) } })
      .then(() => { setActing("bridge"); return loadContext(); }).catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }

  function openAccounts() {
    const remote = actingRemote();
    const accounts = !ctx.has_profile ? [] : identities().map((i) => ({
      avatar: i.active && identityState.profile ? identityState.profile.avatar_url : "", name: (i.active && identityState.profile && identityState.profile.display_name) || i.handle, handle: "@" + i.handle,
      current: !remote && i.active, pick: () => { if (i.active) { setActing("bridge"); render(); } else switchIdentity(i); },
    }));
    // Without a profile the bridge can still act, as an identity it makes.
    if (!ctx.has_profile && bridgeUsable()) accounts.push({ avatar: "", name: "My bridge identity", handle: "", current: !remote, pick: () => { setActing("bridge"); render(); } });
    blueskyLogins.posting().forEach((a) => accounts.push(Object.assign(remoteProfile(a), {
      current: !!remote && remote.did === a.did, pick: () => { setActing(a.did); render(); },
      leave: { label: "Log out", run: () => blueskyLogins.signOut(a.did).finally(() => leftAccount(a.did)) },
    })));
    const add = [];
    if (ctx.has_profile ? canCreateMore() : ctx.profile.access === "eligible") add.push({ label: ctx.has_profile ? "New bridge identity" : "Create bridge profile", run: ctx.has_profile ? openCreateIdentity : openProfileTab });
    if (bridge.offer) add.push({ label: "Sign in to the bridge", run: () => signInToBridge("Bluesky") });
    add.push({ label: "Sign in to a Bluesky account", run: () => signInToPost() });
    accountSwitcher({ text: "Who Reply, Repost, Quote and Like act as here. Your own Bluesky account acts from this browser: its sign-in stays here, and the bridge never sees it.", accounts: accounts, add: add });
  }
  // One of the user's own accounts was signed out of here.
  function leftAccount(id) {
    remoteProfiles.drop(id);
    remoteFound.clear();
    render();
    openAccounts();
  }
  // From the account's own server, which has it whatever Bluesky's AppView
  // says of the account.
  const remoteProfiles = accountProfiles("bluesky-bridge-account-profiles", async (did) => {
    const login = blueskyLogins.get(did);
    if (!login) return null;
    const found = await onPds.call(login, "com.atproto.repo.getRecord", { params: { repo: did, collection: "app.bsky.actor.profile", rkey: "self" } });
    const value = found.value || {}, cid = value.avatar && value.avatar.ref && value.avatar.ref.$link;
    return {
      name: typeof value.displayName === "string" && value.displayName.trim() ? value.displayName : login.handle,
      avatar: typeof cid === "string" ? login.pds + "/xrpc/com.atproto.sync.getBlob?" + new URLSearchParams({ did: did, cid: cid }) : "",
    };
  }, () => { renderSidebar(); if (document.querySelector(".modal .account-row")) openAccounts(); });
  // How one of the user's own accounts shows: {name, handle, avatar}.
  function remoteProfile(login) {
    return Object.assign({ name: login.handle, avatar: "" }, remoteProfiles.of(login.did), { handle: "@" + login.handle });
  }

  function openCreateIdentity() {
    clearOverlays();
    createIdentityView = true;
    mobileMenuOpen = false;
    render();
  }

  function renderCreateIdentityPage(app) {
    const page = bleedPage(() => { createIdentityView = false; render(); });
    const error = errorBox();
    const input = el("input", { type: "text", onkeydown: (e) => { if (e.key === "Enter") { e.preventDefault(); submitBtn.click(); } } });
    const submitBtn = primaryButton("Create", () => {
      error.hide();
      if (!input.value.trim()) { error.show("Choose a handle first."); return; }
      submitBtn.disabled = true;
      api("/widget/api/create_profile", { method: "POST", body: { custom_id: input.value.trim() } })
        .then((data) => {
          if (!data.created) { error.show((data.messages || []).join(" ") || "It wasn't created."); return; }
          toast("Identity created.", true);
          createIdentityView = false;
          steps.closing();
          return loadContext();
        })
        .catch((e) => error.show(e.message))
        .finally(() => { submitBtn.disabled = false; });
    });
    const limit = ctx.is_admin ? "" : " You can have " + ctx.max_identities + " in all.";
    page.appendChild(el("div", { class: "pad" }, [
      el("h2", { text: "New identity" }),
      el("div", { class: "sub", text: "Pick a handle: letters, numbers and hyphens. It becomes your Bluesky handle, like " +
        (ctx.handle_example || "name." + ctx.domain) + ", and gets its own Profile Room." + limit }),
      el("div", { class: "row" }, [field("handle", input), submitBtn]),
      error,
    ]));
    app.appendChild(page);
    setTimeout(() => input.focus(), 0);
  }

  function renderSidebar() {
    document.getElementById("shell").classList.toggle("mobile-menu-open", mobileMenuOpen);
    const bar = document.getElementById("sidebar-nav");
    bar.innerHTML = "";
    bar.appendChild(navItem("close", "Close", false, () => { mobileMenuOpen = false; render(); }, "menu-close"));
    const anyOverlayShowing = !!(profileView || threadView || createIdentityView);
    NAV_ITEMS.forEach((t) => {
      if (t.id === "admin" && !known().is_admin) return;
      bar.appendChild(navItem(t.icon, t.label, !anyOverlayShowing && t.id === currentTab, () => {
        currentTab = t.id;
        clearOverlays();
        mobileMenuOpen = false;
        render();
      }));
    });
    renderIdentityCard(bar);
  }

  function placeholder(app, text) {
    app.appendChild(el("div", { class: "placeholder", text: text }));
  }

  function render() {
    steps.leaving();
    drawPage();
    steps.arrived();
  }

  function drawPage() {
    renderSidebar();
    const app = document.getElementById("app");
    app.innerHTML = "";
    if (connectError) { renderConnectError(app); return; }

    const goingToHome = !profileView && !threadView && !createIdentityView && currentTab === "home";
    if (!goingToHome && window.__homeScrollHandler) {
      window.removeEventListener("scroll", window.__homeScrollHandler);
      window.__homeScrollHandler = null;
    }

    if (goingToHome) { renderHomeTimeline(app); return; }
    if (!ctx) { app.appendChild(connectingNode()); return; }
    if (profileView) { renderProfilePage(app, profileView); return; }
    if (threadView) { renderThreadPage(app, threadView); return; }
    if (createIdentityView) { renderCreateIdentityPage(app); return; }
    if (currentTab === "profile") renderOwnProfileTab(app);
    else if (currentTab === "settings") renderSettingsTab(app);
    else if (currentTab === "admin" && ctx.is_admin) renderAdminTab(app);
    else renderHomeTimeline(app);
  }

  // -- Home: Bluesky feeds --------------------------------------------------------

  function importPost(post, btn, onDone) {
    postActionBusy(btn, true);
    api("/widget/api/import", { method: "POST", body: { url: post.uri } })
      .then((data) => {
        toast("Imported.", true);
        post.already_imported = true;
        post.just_imported = true;
        post.matrix_room_id = data.room_id;
        post.matrix_event_id = data.event_id;
        if (onDone) onDone();
      })
      .catch((e) => { toast(e.message, false); })
      .finally(() => postActionBusy(btn, false));
  }

  // A card that re-renders itself in place after an import, wherever it sits.
  function renderLiveCard(post, opts) {
    let node = null;
    function onChange() {
      const now = renderPostCard(post, onChange, opts, node);
      if (now !== node) node.replaceWith(now);
      node = now;
    }
    node = renderPostCard(post, onChange, opts);
    return node;
  }

  // -- post buttons (shared: ui.js postButtons) -------------------------------------------------------

  // What the user already did to posts, asked of the bridge in batches as
  // cards are drawn; each card is drawn again once it knows.
  const mineWaiting = new Map();
  let mineTimer = null;
  // What the user did here, by post: {mine, at}. An answer asked for before
  // then, or a fresh copy of the post from a feed refresh, doesn't undo it.
  const myActs = new Map();
  function acted(post) {
    myActs.set(post.uri, { mine: post.mine, at: performance.now() });
    if (myActs.size > 500) myActs.delete(myActs.keys().next().value);
  }
  function wantMine(post, onChange) {
    if (post.mine !== undefined || !actingViaBridge()) return;
    // A fresh copy of a post just acted on starts out as the user left it.
    const act = myActs.get(post.uri);
    post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : null;
    if (!mineWaiting.has(post.uri)) mineWaiting.set(post.uri, []);
    mineWaiting.get(post.uri).push({ post: post, onChange: onChange });
    clearTimeout(mineTimer);
    mineTimer = setTimeout(askMine, 60);
  }
  function askMine() {
    const batch = new Map(mineWaiting);
    mineWaiting.clear();
    const uris = [...batch.keys()];
    const askedAt = performance.now();
    for (let i = 0; i < uris.length; i += 100) {
      const part = uris.slice(i, i + 100);
      api("/widget/api/post/mine", { method: "POST", body: { uris: part } }).then((data) => {
        part.forEach((uri) => (batch.get(uri) || []).forEach((w) => {
          let m = data.posts[uri] || null;
          const act = myActs.get(uri);
          // Also for a while after: a Matrix reaction reaches the bridge's
          // records only once the homeserver has passed it on.
          if (act && (act.at >= askedAt || performance.now() - act.at < 120000)) m = Object.assign({}, m, { like: act.mine.like, repost: act.mine.repost, reactions: act.mine.reactions });
          w.post.mine = m;
          if (m && m.room_id) Object.assign(w.post, { already_imported: true, matrix_room_id: m.room_id, matrix_event_id: m.event_id });
          w.onChange();
        }));
      }).catch(() => part.forEach((uri) => (batch.get(uri) || []).forEach((w) => { w.post.mine = undefined; })));
    }
  }
  // Acting through the bridge, as one of the user's Bluesky identities,
  // unless the user picked their own Bluesky account to act as
  // (actingRemote).
  function bridgeUsable() { return !!(ctx && sessionId && !outsider && !bridge.absent); }
  function actingViaBridge() { return bridgeUsable() && !actingRemote(); }
  // Who the post buttons act as, kept in this browser by Matrix user
  // (separate from the bridge's own active identity): "bridge", or the DID
  // of an account signed in here. Unset: the bridge where it can, else the
  // first such account.
  const ACTING_KEY = "bluesky-bridge-acting-as";
  function actingChoice() { return recall(ACTING_KEY)[(ctx && ctx.matrix_user_id) || ""] || ""; }
  function setActing(choice) {
    const all = recall(ACTING_KEY);
    all[(ctx && ctx.matrix_user_id) || ""] = choice;
    remember(ACTING_KEY, all);
    // What the buttons show is for whoever acted before.
    myActs.clear();
    if (homeState) homeState.posts.forEach((p) => { p.mine = undefined; });
    // Following is whom the acting account follows.
    if (homeState && homeState.feed === "following") homeState = null;
    steps.forgetFeeds();
  }
  // {did, handle, pds}: the user's own account, acting through its PDS;
  // null for the bridge (or nobody).
  function actingRemote() {
    const accounts = blueskyLogins.posting();
    if (!accounts.length) return null;
    const choice = actingChoice();
    if (choice === "bridge" && bridgeUsable()) return null;
    return accounts.find((a) => a.did === choice) || (bridgeUsable() ? null : accounts[0]);
  }
  let postCapsAsked = null;
  function askPostCaps() {
    if (!postCapsAsked) postCapsAsked = widgetHost.request(postCapabilities(ctx.matrix_user_id)).catch(() => widgetHost.approved);
    return postCapsAsked;
  }
  let packsLoaded = null;
  function myPacks() {
    if (!packsLoaded) packsLoaded = askPostCaps().then(imagePacks).catch(() => []);
    return packsLoaded;
  }
  function needSignIn(what) {
    const choices = [{ label: "Cancel" }, { label: "Use my Bluesky account", primary: !bridge.offer, run: () => signInToPost() }];
    if (bridge.offer) choices.push({ label: "Sign In to the Bridge", primary: true, run: () => signInToBridge("Bluesky") });
    choiceModal("Sign in to " + what, "To " + what + ", sign in to a Bluesky bridge with a Bluesky identity, or with your own Bluesky account, which then acts for you from this browser.", choices);
  }
  // A sign-in to the user's own Bluesky account, made the account the
  // buttons act as. Its tokens stay in this browser. OAuth needs the
  // bridge, which takes the code the account's server sends back; an app
  // password needs nothing else.
  // again: {handle, error}, when a sign-in on the server's page failed.
  function signInToPost(then, again) {
    const oauth = !!sessionId && !bridge.absent;
    const body = modalBody("Your Bluesky account");
    const handle = el("input", { type: "text", placeholder: "alice.bsky.social", autocomplete: "username", "aria-label": "Handle" });
    const password = el("input", { type: "password", placeholder: oauth ? "Optional" : "xxxx-xxxx-xxxx-xxxx", autocomplete: "current-password", "aria-label": "App password" });
    const error = errorBox();
    body.appendChild(el("div", { class: "sub", text: "Reply, Repost, Quote and Like then act as that account, from this browser: its sign-in stays here, and the bridge never sees it." }));
    body.appendChild(field("Handle", handle));
    body.appendChild(field("App password", password));
    body.appendChild(el("div", { class: "sub small", text: (oauth ? "Leave it empty to sign in on your Bluesky server's own page instead. " : "")
      + "Bluesky makes app passwords in Settings, Privacy and security, App passwords." }));
    body.appendChild(error);
    if (again) { handle.value = again.handle; error.show(again.error); }
    let busy = false;
    async function go(e) {
      const btn = e.currentTarget;
      if (busy) return;
      const who = handle.value.trim(), secret = password.value.trim();
      if (!who) { error.show("Enter your handle."); return; }
      if (!secret && !oauth) { error.show("Enter an app password."); return; }
      busy = true;
      btn.disabled = true;
      error.hide();
      // Opened now, while the click still allows it, and sent to the sign-in
      // page once there is one.
      const popup = secret ? null : window.open("", "bluesky-bridge-login", "width=500,height=700");
      const closePopup = () => { if (popup && !popup.closed) popup.close(); };
      const waiting = secret ? null : waitingDialog({
        title: "Waiting for your Bluesky server",
        text: "Approve the sign-in for " + who + " on the page that opens. This closes by itself once you have.",
        onstop: closePopup,
      });
      try {
        const login = secret ? await blueskyLogins.withPassword(who, secret) : await signInWithOAuth(who, popup, waiting);
        setActing(login.did);
        remoteFound.clear();
        if (waiting) waiting.close(); else closeModal();
        toast("Signed in. The buttons now act as @" + login.handle + ".", true);
        if (then) then(); else render();
      } catch (err) {
        if (err.cancelled) return;
        const said = err.message || String(err);
        if (secret) { error.show(said); return; }
        closePopup();
        waiting.close();
        signInToPost(then, { handle: who, error: said + " You can use an app password instead." });
      } finally {
        busy = false;
        btn.disabled = false;
      }
    }
    password.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); go({ currentTarget: signInBtn }); } });
    const signInBtn = primaryButton("Sign In", go);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), signInBtn]));
    openModal(body);
    setTimeout(() => handle.focus(), 0);
  }
  // waiting: the dialog shown meanwhile, where the user can give up.
  async function signInWithOAuth(handle, popup, waiting) {
    // The page is known by the bridge's client metadata, whose own address
    // has to be the one it names.
    const clientId = new URL(bridge.url("/widget/api/direct_login/client_metadata.json"), location.href).href;
    let meta = {};
    try { meta = await (await fetch(clientId, { credentials: "omit" })).json(); } catch (e) {}
    if (!meta || meta.client_id !== clientId || !Array.isArray(meta.redirect_uris)) throw new Error("Signing in on your server's page isn't set up for this address.");
    return blueskyLogins.withOAuth(handle, clientId, meta.redirect_uris[0],
      () => api("/widget/api/direct_login/start", { method: "POST" }).then((d) => d.state),
      async (state) => {
        waiting.check();
        const answer = await api("/widget/api/direct_login/code?state=" + encodeURIComponent(state));
        waiting.check();
        return answer;
      },
      (url) => {
        waiting.check();
        if (popup && !popup.closed) popup.location.href = url;
        else window.open(url, "bluesky-bridge-login", "width=500,height=700");
      });
  }
  // Without the bridge (signed out, or a user it doesn't serve), what can
  // still be done is in Matrix, through the client: reposts and quotes as
  // cards of their own (ui.js linkCardContent), never tied to a Matrix
  // copy of the post. Which of them the user made, to undo, is kept in
  // this browser.
  function inMatrixOnly() { return !actingViaBridge() && !!(ctx && ctx.matrix_user_id) && widgetHost.present(); }
  const MATRIX_REPOSTS_KEY = "bluesky-bridge-matrix-reposts";
  function matrixRepostOf(uri) {
    const events = recall(MATRIX_REPOSTS_KEY)[uri];
    return Array.isArray(events) && events.length ? { events: events } : null;
  }
  function keepMatrixRepost(uri, events) {
    const all = recall(MATRIX_REPOSTS_KEY);
    delete all[uri];
    if (events) all[uri] = events;
    const uris = Object.keys(all);
    uris.slice(0, Math.max(0, uris.length - 500)).forEach((u) => { delete all[u]; });
    remember(MATRIX_REPOSTS_KEY, all);
  }
  function externalPost(post) {
    // As plain text: the post's HTML isn't fit for an event as it is.
    const html = (post.content_html || "").replace(/<br\s*\/?>/gi, "\n").replace(/<\/p>\s*<p[^>]*>/gi, "\n\n");
    const text = (setHtml(el("div"), html).textContent || "").trim();
    return { name: post.author.display_name || post.author.handle, url: post.url || post.uri, text: text };
  }
  // The room reposts go to without a bridge when the user has no profile
  // room, or prefers another (needProfileToRepost): kept in this browser,
  // by Matrix user.
  const REPOST_ROOM_KEY = "bluesky-bridge-repost-room";
  function repostRoomId() { return recall(REPOST_ROOM_KEY)[ctx.matrix_user_id] || ""; }
  function setRepostRoom(roomId) {
    const all = recall(REPOST_ROOM_KEY);
    if (roomId) all[ctx.matrix_user_id] = roomId; else delete all[ctx.matrix_user_id];
    remember(REPOST_ROOM_KEY, all);
  }
  // Where a repost goes without a bridge: the chosen repost room while the
  // user can still post there, else their profile room. null: neither.
  async function matrixRepostRoom() {
    await askPostCaps();
    const rooms = await postableRooms(ctx.matrix_user_id).catch(() => []);
    const chosen = repostRoomId();
    return (chosen && rooms.find((r) => r.room_id === chosen)) || ownProfileRoom(rooms, ctx.matrix_user_id);
  }
  async function chooseRepostRoom(then) {
    await askPostCaps();
    const rooms = await postableRooms(ctx.matrix_user_id, repostRoomId()).catch(() => []);
    const r = await pickPostRoom(rooms, "Repost to", true);
    if (!r) return null;
    setRepostRoom(r.room_id);
    toast("Reposts now go to " + r.name + ". Change it in Settings.", true);
    if (then) then(r);
    return r;
  }
  // Haven's own Create Profile; elsewhere, what to use instead.
  async function createMatrixProfile(post, onChange) {
    const r = await widgetHost.openHavenCreateProfile();
    if (r && !r.error) {
      ownProfileFound = null;
      toast("Finish making your profile in Haven, then repost again.", true);
      return;
    }
    choiceModal("Can't create a profile here", "Creating a profile room needs an MSC4501 client like Haven.", [
      { label: "Back", primary: true, run: () => needProfileToRepost(post, onChange) },
    ]);
  }
  let ownProfileFound = null;
  function myMatrixProfile() {
    if (!ownProfileFound) {
      ownProfileFound = askPostCaps().then(() => postableRooms(ctx.matrix_user_id)).then((rooms) => ownProfileRoom(rooms, ctx.matrix_user_id), () => null);
      ownProfileFound.then((r) => { if (!r) ownProfileFound = null; });
    }
    return ownProfileFound;
  }

  // Acting as the user's own Bluesky account (actingRemote).

  // The post as the account sees it (its ref, its thread's root, and the
  // account's like and repost of it), by post uri.
  const remoteFound = new Map();
  function keepFound(login, found) {
    remoteFound.set(login.did + " " + found.ref.uri, found);
    if (remoteFound.size > 500) remoteFound.delete(remoteFound.keys().next().value);
  }
  async function remotePost(login, post) {
    const key = login.did + " " + post.uri;
    if (remoteFound.has(key)) return remoteFound.get(key);
    // A post the server won't look up (400) is one it can't reach; an
    // ended sign-in or an unreachable server says so itself.
    const view = (await onPds.posts(login, [post.uri]).catch((e) => { if (e instanceof AccountRefused && e.status === 400) return []; throw e; }))[0];
    if (!view) throw new Error("Can't reach this post from @" + login.handle + ".");
    const found = foundOf(view, login.did);
    keepFound(login, found);
    return found;
  }
  // What the account did to a post, as far as the page knows: a copy
  // loaded as the account says, and so does one looked up since.
  function remoteMine(post, login) {
    const v = post.viewer && post.viewer.did === login.did ? post.viewer : remoteFound.get(login.did + " " + post.uri);
    const local = matrixRepostOf(post.uri);
    const repost = v && v.repost ? { network: true } : null;
    return {
      like: v && v.like ? { network: true } : null,
      repost: repost || local ? Object.assign({}, repost, local) : null,
      reactions: [],
    };
  }
  // Asked of the account's PDS in batches as cards are drawn; each card is
  // drawn again once it knows.
  const remoteWaiting = new Map();
  let remoteTimer = null;
  function wantRemoteMine(login, post, onChange) {
    if ((post.viewer && post.viewer.did === login.did) || remoteFound.has(login.did + " " + post.uri)) return;
    if (!remoteWaiting.has(post.uri)) remoteWaiting.set(post.uri, []);
    remoteWaiting.get(post.uri).push({ post: post, onChange: onChange });
    clearTimeout(remoteTimer);
    remoteTimer = setTimeout(() => askRemoteMine(login), 60);
  }
  function askRemoteMine(login) {
    const batch = new Map(remoteWaiting);
    remoteWaiting.clear();
    const uris = [...batch.keys()];
    for (let i = 0; i < uris.length; i += 25) {
      const part = uris.slice(i, i + 25);
      onPds.posts(login, part).then((views) => {
        views.forEach((view) => keepFound(login, foundOf(view, login.did)));
        part.forEach((uri) => (batch.get(uri) || []).forEach((w) => {
          // Not when it was acted on meanwhile, or another account acts now.
          const act = myActs.get(uri);
          const current = actingRemote();
          if ((act && performance.now() - act.at < 120000) || !current || current.did !== login.did) return;
          w.post.mine = remoteMine(w.post, login);
          w.onChange();
        }));
      }).catch(() => {});
    }
  }
  // Where a repost or quote goes when acting as one's own account: Bluesky,
  // Matrix (as a card, see linkCardContent) or both. Asked each time unless
  // the user said not to (kept in this browser, changed in Settings). Only
  // Bluesky outside a Matrix client.
  const SHARE_TARGET_KEY = "bluesky-bridge-share-target";
  function shareTarget() { return recall(SHARE_TARGET_KEY)[(ctx && ctx.matrix_user_id) || ""] || ""; }
  function setShareTarget(value) {
    const all = recall(SHARE_TARGET_KEY);
    if (value) all[(ctx && ctx.matrix_user_id) || ""] = value; else delete all[(ctx && ctx.matrix_user_id) || ""];
    remember(SHARE_TARGET_KEY, all);
  }
  const SHARE_TARGETS = { matrix: { matrix: true }, network: { network: true }, both: { matrix: true, network: true } };
  function askShareTarget(verb, login) {
    if (!inMatrixOnly()) return Promise.resolve(SHARE_TARGETS.network);
    const kept = SHARE_TARGETS[shareTarget()];
    if (kept) return Promise.resolve(kept);
    return new Promise((resolve) => {
      let remembered = false, answer = null;
      const body = modalBody(verb + " where?");
      body.appendChild(el("div", { class: "sub", text: "On Bluesky as @" + login.handle + ", in Matrix as a card in your rooms, or both." }));
      body.appendChild(checkRow("Don't ask again (change it in Settings)", false, (on) => { remembered = on; }));
      const pick = (value) => () => {
        answer = value;
        if (remembered) setShareTarget(value);
        closeModal();
      };
      body.appendChild(modalActions([
        plainButton("Matrix", pick("matrix")),
        plainButton("Bluesky", pick("network")),
        primaryButton("Both", pick("both")),
      ]));
      openModal(body, () => resolve(answer ? SHARE_TARGETS[answer] : null));
    });
  }
  // The composer's file, put on the account's PDS: an images or video
  // embed, or null without one. Checked before anything is posted.
  function remoteFileFits(composed) {
    const type = composed.file ? composed.file.type || "" : "image/";
    if (/^video\//.test(type)) videoFits(composed.file);
    else if (!/^image\//.test(type)) throw new Error("Only pictures and MP4 videos can go to Bluesky from here.");
  }
  async function remoteMedia(login, composed) {
    const file = composed.file;
    return file ? uploadOnce(file, "bluesky", () => uploadMedia(login, file)) : null;
  }
  async function uploadMedia(login, file) {
    if (!/^video\//.test(file.type || "")) return onPds.picture(login, file);
    const dims = await mediaSize(file, "video").catch(() => null);
    return onPds.video(login, file, dims && dims.w && dims.h ? { width: dims.w, height: dims.h } : null);
  }
  // A repost on Bluesky, unless the account made one already.
  async function networkRepost(login, post) {
    const found = await remotePost(login, post);
    if (!found.repost) found.repost = await onPds.repost(login, found.ref);
  }

  function sent(r) {
    const problem = widgetError(r);
    if (problem) throw new Error(problem);
    return r.event_id;
  }
  async function redactAll(events) {
    if (events.length && !canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to undo it.");
    for (const e of events) sent(await widgetHost.redact(e.room_id, e.event_id));
  }
  // A slow homeserver (504) partway through bringing a post in: the work
  // done so far stays done, so asking again finishes it.
  async function patiently(call) {
    for (let tries = 1; ; tries++) {
      try { return await call(); } catch (e) { if (e.status !== 504 || tries >= 3) throw e; }
    }
  }
  function preparePost(post, purpose) {
    return patiently(() => api("/widget/api/post/prepare", { method: "POST", body: { uri: post.uri, purpose: purpose } })).then((p) => {
      Object.assign(post, { already_imported: true, matrix_room_id: p.room_id, matrix_event_id: p.event_id });
      if (post.mine) post.mine.member = p.member;
      return p;
    });
  }
  function bump(post, field, by) {
    post.counts = post.counts || { replies: 0, reposts: 0, likes: 0 };
    post.counts[field] = Math.max(0, (post.counts[field] || 0) + by);
  }
  function previewOf(post) {
    return postPreview({ avatar: post.author.avatar_url, name: post.author.display_name || post.author.handle, html: post.content_html, media: post.media });
  }

  // A like (👍) or, in the post's Matrix room, any reaction: there when the
  // user is in that room, otherwise a like straight on Bluesky (it has no
  // other reactions). Again: undone.
  async function react(post, btn, onChange, key, shortcode) {
    const login = actingRemote();
    if (login) { remoteLike(login, post, btn, onChange); return; }
    if (!actingViaBridge()) { needSignIn("like posts"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    const isLike = key === LIKE_KEY;
    const current = isLike ? mine.like : (mine.reactions || []).find((r) => r.key === key);
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (current) {
        if (current.events && current.events.length) await redactAll(current.events);
        else await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key, undo: true } });
        if (isLike) { mine.like = null; bump(post, "likes", -1); }
        else mine.reactions = mine.reactions.filter((r) => r.key !== key);
      } else {
        let events = [];
        if (post.matrix_room_id && post.matrix_event_id && mine.member && canSend("m.reaction")) {
          const content = { "m.relates_to": { rel_type: "m.annotation", event_id: post.matrix_event_id, key: key } };
          if (shortcode) content.shortcode = shortcode;
          events = [{ room_id: post.matrix_room_id, event_id: sent(await widgetHost.sendEvent(post.matrix_room_id, "m.reaction", content)) }];
        } else {
          await api("/widget/api/post/react", { method: "POST", body: { uri: post.uri, key: key } });
        }
        if (isLike) { mine.like = { events: events }; bump(post, "likes", 1); }
        else (mine.reactions = mine.reactions || []).push({ key: key, events: events });
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A like as the user's own account: a like record of theirs. Again: the
  // record is deleted.
  async function remoteLike(login, post, btn, onChange) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    postActionBusy(btn, true);
    try {
      const found = await remotePost(login, post);
      const undo = !!mine.like;
      // Already liked there (a copy from elsewhere didn't say): now shown.
      if (!undo && found.like) mine.like = { network: true };
      else {
        if (undo && found.like) await onPds.remove(login, found.like);
        else if (!undo) found.like = await onPds.like(login, found.ref);
        if (undo) found.like = null;
        mine.like = undo ? null : { network: true };
        bump(post, "likes", undo ? -1 : 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  function needProfileToRepost(post, onChange) {
    const p = known().profile || {};
    const choices = [{ label: "Quote Post", run: () => openQuote(post, onChange) }];
    if (!actingViaBridge()) {
      choices.push({ label: "Choose a Repost Room", run: () => chooseRepostRoom(() => matrixRepost(post, null, onChange)) });
      if (bridge.offer) choices.push({ label: "Sign In", run: () => signInToBridge("Bluesky") });
      choices.push({ label: "Create Profile", primary: true, run: () => createMatrixProfile(post, onChange) });
      choiceModal("You need a profile to repost",
        "Reposts go to your profile room, and none of your rooms is one. You can create one, pick any room of yours for reposts instead, or quote the post in one of your rooms.", choices);
      return;
    }
    if (p.access === "eligible") choices.push({ label: "Create Profile", primary: true, run: () => { currentTab = "profile"; render(); openCreateProfile(); } });
    choiceModal("You need a profile to repost", "Reposts go to your profile, which you don't have yet. You can quote the post in one of your rooms instead.", choices);
  }

  // A repost: a record of the post in the user's Profile Room (and a 🔁 on
  // it where they can react), which the bridge sends out as a repost.
  async function repost(post, btn, onChange) {
    const login = actingRemote();
    if (login) { remoteRepost(login, post, btn, onChange); return; }
    if (inMatrixOnly()) { matrixRepost(post, btn, onChange); return; }
    if (!actingViaBridge()) { needSignIn("repost"); return; }
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    if (!mine.repost && !ctx.profile_room) { needProfileToRepost(post, onChange); return; }
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        bump(post, "reposts", -1);
      } else {
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const p = await preparePost(post, "repost");
        const room = p.profile_room || ctx.profile_room;
        const events = [{ room_id: room, event_id: sent(await widgetHost.sendEvent(room, "m.room.message", repostContent(p))) }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        mine.repost = { events: events };
        bump(post, "reposts", 1);
      }
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A repost as the user's own account: a repost record of theirs, a card
  // in Matrix (see matrixRepost), or both, as askShareTarget says. Again:
  // all of it is undone.
  async function remoteRepost(login, post, btn, onChange) {
    const mine = post.mine || (post.mine = remoteMine(post, login));
    if (mine.repost) {
      postActionBusy(btn, true);
      try {
        await askPostCaps();
        if (mine.repost.network) {
          const found = await remotePost(login, post);
          if (found.repost) await onPds.remove(login, found.repost);
          found.repost = null;
        }
        if (mine.repost.events) { await redactAll(mine.repost.events); keepMatrixRepost(post.uri, null); }
        mine.repost = null;
        bump(post, "reposts", -1);
        acted(post);
        onChange();
      } catch (e) {
        toast(e.message || String(e), false);
      } finally {
        postActionBusy(btn, false);
      }
      return;
    }
    const where = await askShareTarget("Repost", login);
    if (!where) return;
    postActionBusy(btn, true);
    try {
      let room = null;
      if (where.matrix) {
        room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
      }
      const done = {};
      if (where.network) {
        await networkRepost(login, post);
        done.network = true;
      }
      if (room) {
        done.events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        keepMatrixRepost(post.uri, done.events);
      }
      mine.repost = done;
      bump(post, "reposts", 1);
      acted(post);
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A quote as the user's own account: a post of theirs embedding this one
  // (with the composer's picture or video, if any, beside it).
  async function remoteQuote(login, post, composed) {
    const found = await remotePost(login, post);
    if (found.embeddingDisabled) throw new Error("Its author doesn't let it be quoted.");
    const quoted = { $type: "app.bsky.embed.record", record: found.ref };
    const media = await remoteMedia(login, composed);
    return onPds.post(login, composed.body || "", {
      embed: media ? { $type: "app.bsky.embed.recordWithMedia", record: quoted, media: media } : quoted,
    });
  }

  // A repost without the bridge: a card in the user's profile room.
  async function matrixRepost(post, btn, onChange) {
    const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
    postActionBusy(btn, true);
    try {
      await askPostCaps();
      if (mine.repost) {
        await redactAll(mine.repost.events || []);
        mine.repost = null;
        keepMatrixRepost(post.uri, null);
        bump(post, "reposts", -1);
      } else {
        const room = await matrixRepostRoom();
        if (!room) { needProfileToRepost(post, onChange); return; }
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const events = [{ room_id: room.room_id, event_id: sent(await widgetHost.sendEvent(room.room_id, "m.room.message", linkCardContent({ body: "" }, externalPost(post)))) }];
        mine.repost = { events: events };
        keepMatrixRepost(post.uri, events);
        bump(post, "reposts", 1);
      }
      onChange();
    } catch (e) {
      toast(e.message || String(e), false);
    } finally {
      postActionBusy(btn, false);
    }
  }

  // A quote, to a room the user picks ("Your Profile" first). Without words
  // it's a plain repost there.
  async function openQuote(post, onChange, initial) {
    const viaBridge = actingViaBridge();
    const login = actingRemote();
    if (!viaBridge && !login && !inMatrixOnly()) { needSignIn("quote posts"); return; }
    // As the user's own account: on Bluesky, in Matrix, or both.
    const where = login ? await askShareTarget("Quote", login) : { matrix: true };
    if (!where) return;
    if (!where.matrix) { openNetworkQuote(login, post, onChange, initial); return; }
    await askPostCaps();
    const me = ctx.matrix_user_id;
    const profileRoom = viaBridge ? ctx.profile_room : ((await myMatrixProfile()) || {}).room_id;
    const roomsLoaded = postableRooms(me, profileRoom).catch(() => []);
    let target = null;
    const label = el("span", { class: "text", text: "Select a room" });
    const pic = el("span", {}, [avatarEl("", "?", "")]);
    function setTarget(r) {
      target = r;
      label.textContent = r.room_id === profileRoom ? "Your Profile" : r.name;
      pic.replaceChildren(mxcAvatar(r.avatar, r.name, ""));
    }
    let composer = null;
    const postTo = el("button", { type: "button", class: "post-to-btn", onclick: async () => {
      composer.suspend();
      const r = await pickPostRoom(await roomsLoaded);
      composer.resume();
      if (r) setTarget(r);
    } }, [pic, label, icon("chevron-down")]);
    roomsLoaded.then((rooms) => {
      if (target) return;
      const first = rooms.find((r) => r.room_id === profileRoom) || rooms.find((r) => r.social) || rooms[0];
      if (first) setTarget(first);
    });
    // Already posted there by a send that then failed in Matrix.
    let onNetwork = false;
    composer = composerModal({
      failed: (problem) => onNetwork ? "Posted on Bluesky, but not in Matrix (" + problem + "). Send again to post it there only." : problem,
      title: "Quote post", placeholder: "Add your comment…", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("div", { class: "post-to" }, [el("span", { text: "Post to:" }), postTo]),
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", packs: myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        if (!target) throw new Error("Choose a room to post to.");
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to post for you.");
        const mine = post.mine || (post.mine = { like: null, repost: null, reactions: [] });
        // On Bluesky first: if that fails, nothing went to Matrix.
        if (where.network && !onNetwork) {
          if (saysSomething(composed)) { remoteFileFits(composed); await remoteQuote(login, post, composed); }
          else if (!(mine.repost && mine.repost.network)) await networkRepost(login, post);
          onNetwork = true;
        }
        if (!viaBridge) {
          const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", linkCardContent(composed, externalPost(post))));
          if (!saysSomething(composed) && !(mine.repost && mine.repost.events)) {
            const had = !!mine.repost;
            mine.repost = Object.assign({}, mine.repost, { events: [{ room_id: target.room_id, event_id: id }] }, where.network ? { network: true } : {});
            keepMatrixRepost(post.uri, mine.repost.events);
            if (!had) bump(post, "reposts", 1);
            acted(post);
          }
          toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
          onChange();
          return;
        }
        const p = await preparePost(post, "quote");
        const content = saysSomething(composed) ? quoteContent(composed, p) : repostContent(p);
        const id = sent(await widgetHost.sendEvent(target.room_id, "m.room.message", content));
        const events = [{ room_id: target.room_id, event_id: id }];
        if (p.member && canSend("m.reaction")) {
          const r = await widgetHost.sendEvent(p.room_id, "m.reaction", { "m.relates_to": { rel_type: "m.annotation", event_id: p.event_id, key: REPOST_KEY } });
          if (!widgetError(r)) events.push({ room_id: p.room_id, event_id: r.event_id });
        }
        if (!saysSomething(composed) && !mine.repost) { mine.repost = { events: events }; bump(post, "reposts", 1); acted(post); }
        toast(saysSomething(composed) ? "Quoted." : "Reposted.", true);
        onChange();
      },
    });
    composer.open();
  }

  // A quote on Bluesky only, as the user's own account: no room to pick.
  function openNetworkQuote(login, post, onChange, initial) {
    composerModal({
      title: "Quote post", placeholder: "Add your comment\u2026", rows: 3, preview: previewOf(post), allowEmpty: true, initial: initial,
      footer: el("span", { class: "muted small", text: "As @" + login.handle + " on Bluesky" }),
      sendLabel: (text, hasFile) => text.trim() || hasFile ? "Quote Post" : "Repost", attach: () => null,
      onSend: async (composed) => {
        const mine = post.mine || (post.mine = remoteMine(post, login));
        if (saysSomething(composed)) {
          remoteFileFits(composed);
          await remoteQuote(login, post, composed);
          toast("Quoted.", true);
        } else {
          await networkRepost(login, post);
          if (!mine.repost) bump(post, "reposts", 1);
          mine.repost = Object.assign({}, mine.repost, { network: true });
          acted(post);
          toast("Reposted.", true);
        }
        onChange();
      },
    }).open();
  }

  // Who a reply sent from here shows as until the thread has it: the
  // account acting (login: the user's own network account).
  function sentAs(login) {
    if (login) return { name: login.handle || "You", handle: login.handle ? "@" + String(login.handle).replace(/^@/, "") : "" };
    const a = identityState.profile || (ctx && ctx.profile) || {};
    const handle = a.handle || (ctx && ctx.own_handle) || "";
    return { name: a.display_name || handle, handle: handle ? "@" + handle : "", avatar: a.avatar_url };
  }
  // A reply sent: shown at once under the post in its open thread.
  function replySent(post, composed, login) {
    keepSentReply(post.uri, composed, sentAs(login));
    if (threadView) render();
  }

  // A reply as the user's own account, on Bluesky only.
  function openNetworkReply(login, post, onChange) {
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply\u2026", rows: 4,
      preview: previewOf(post), previewFirst: true,
      footer: el("span", { class: "muted small", text: "As @" + login.handle + " on Bluesky" }),
      sendLabel: () => "Reply", attach: () => null,
      onSend: async (composed) => {
        remoteFileFits(composed);
        const found = await remotePost(login, post);
        if (found.replyDisabled) throw new Error("Its author limits who can reply to it.");
        await onPds.post(login, composed.body || "", { reply: { root: found.root, parent: found.ref }, embed: await remoteMedia(login, composed) });
        bump(post, "replies", 1);
        replySent(post, composed, login);
        toast("Replied.", true);
        onChange();
      },
    }).open();
  }

  // The user's own posts: Edit and Delete. Through the bridge, a post the
  // user sent in Matrix is changed by their client through the widget API;
  // a reply the bridge sent for them (post/reply), by the bridge. Bluesky
  // has no edits: the bridge carries one of a Profile Room post only
  // (mine.editable), so a reply offers Delete alone. As their own account,
  // Delete is the post record's deletion on its PDS.
  function ownOnNetwork(post, login) {
    return (post.author.did || (recordPath(post.uri || "") || {}).repo || "") === login.did;
  }
  function ownMenu(post, onChange) {
    const login = actingRemote();
    const mine = post.mine || {};
    if (login ? !ownOnNetwork(post, login) : !(actingViaBridge() && mine.own)) return null;
    return moreMenu([
      !login && mine.editable ? { label: "Edit", run: () => editOwn(post, onChange) } : null,
      { label: "Delete", danger: true,
        confirm: { title: "Delete this post?", text: login ? "It's deleted on Bluesky." : "It's deleted on Bluesky and in Matrix.", button: "Delete", danger: true },
        run: () => (login ? deleteOnNetwork(login, post, onChange) : deleteOwn(post, onChange)).catch((e) => toast(e.message, false)) },
    ], "Your post");
  }
  function ownAsked(post) {
    return api("/widget/api/post/own", { method: "POST", body: { uri: post.uri } });
  }
  async function editOwn(post, onChange) {
    let own;
    try { own = await ownAsked(post); } catch (e) { toast(e.message, false); return; }
    if (!own.editable || own.by !== "user") { toast("Bluesky has no edits for this post. Delete it and post again instead.", false); return; }
    composerModal({
      title: "Edit your post", placeholder: own.media ? "Caption (optional)" : "Write something\u2026", rows: 4,
      initial: own.body, packs: myPacks(), sendLabel: () => "Save",
      onSend: async (composed) => {
        if (!own.media && !composed.body) throw new Error("Write something first.");
        await askPostCaps();
        if (!canSend("m.room.message")) throw new Error("Your Matrix client didn't allow this widget to edit it.");
        sent(await widgetHost.sendEvent(own.room_id, "m.room.message", editContent(composed, own.event_id, own.media)));
        post.content_html = composed.format ? composed.formatted_body : textHtml(composed.body);
        toast("Edited. The bridge updates it on Bluesky in a moment.", true);
        onChange();
      },
    }).open();
  }
  async function deleteOwn(post, onChange) {
    const own = await ownAsked(post);
    if (own.by === "user") {
      await askPostCaps();
      if (!canSend("m.room.redaction")) throw new Error("Your Matrix client didn't allow this widget to delete it.");
      sent(await widgetHost.redact(own.room_id, own.event_id));
    } else {
      await patiently(() => api("/widget/api/post/delete", { method: "POST", body: { uri: post.uri } }));
    }
    post.deleted = true;
    toast("Deleted.", true);
    onChange();
  }
  async function deleteOnNetwork(login, post, onChange) {
    await onPds.remove(login, post.uri);
    post.deleted = true;
    toast("Deleted on Bluesky.", true);
    onChange();
  }

  // A reply: sent by the user in the post's thread when they are in its
  // room, otherwise by the bridge for them (with their name and picture).
  // With a Profile Room, optionally also cross-posted there (Haven's
  // crossPostReplies), only once the reply itself has gone out.
  const CROSS_POST_KEY = "bluesky-bridge-cross-post-replies";
  function openReply(post, onChange) {
    const login = actingRemote();
    if (login) { openNetworkReply(login, post, onChange); return; }
    if (!actingViaBridge()) { needSignIn("reply"); return; }
    askPostCaps();
    let crossPost = !!recall(CROSS_POST_KEY).on;
    const extra = ctx.profile_room
      ? checkRow("Also post this reply to your profile", crossPost, (on) => { crossPost = on; remember(CROSS_POST_KEY, { on: on }); })
      : null;
    composerModal({
      title: "Reply to " + (post.author.display_name || post.author.handle), placeholder: "Write a reply…", rows: 4,
      preview: previewOf(post), previewFirst: true, extra: extra, sendLabel: () => "Reply", packs: myPacks(), attach: (file) => widgetHost.upload(file),
      onSend: async (composed) => {
        await askPostCaps();
        const p = await preparePost(post, "reply");
        if (p.member && canSend("m.room.message")) {
          sent(await widgetHost.sendEvent(p.room_id, "m.room.message", replyContent(composed, p.thread_root, p.event_id)));
        } else {
          await patiently(() => api("/widget/api/post/reply", { method: "POST", body: { uri: post.uri, content: composed } }));
        }
        bump(post, "replies", 1);
        replySent(post, composed, null);
        if (crossPost && ctx.profile_room && canSend("m.room.message")) {
          const r = await widgetHost.sendEvent(ctx.profile_room, "m.room.message", replyRecordContent(composed, p));
          if (widgetError(r)) toast("Replied, but it couldn't be posted to your profile: " + widgetError(r), false);
          else toast("Replied, and posted to your profile.", true);
        } else {
          toast("Replied.", true);
        }
        onChange();
      },
    }).open();
  }

  function buttonsFor(post, onChange) {
    wantMine(post, onChange);
    const login = actingRemote();
    if (post.mine === undefined && login) {
      const act = myActs.get(post.uri);
      post.mine = act && performance.now() - act.at < 120000 ? Object.assign({}, act.mine) : remoteMine(post, login);
      wantRemoteMine(login, post, onChange);
    }
    if (post.mine === undefined && inMatrixOnly()) post.mine = { like: null, repost: matrixRepostOf(post.uri), reactions: [] };
    const counts = post.counts || { replies: 0, reposts: 0, likes: 0 };
    const mine = post.mine || {};
    // The reaction picker only where a reaction can land: the post's room in
    // Matrix (Bluesky itself has only likes).
    const picker = actingViaBridge() && mine.member ? () => ({
      packs: myPacks(),
      chosen: new Set((mine.reactions || []).map((r) => r.key).concat(mine.like ? [LIKE_KEY] : [])),
      onPick: (choice) => react(post, null, onChange, choice.key, choice.shortcode),
    }) : null;
    return postButtons({
      replies: counts.replies, reposts: counts.reposts, likes: counts.likes,
      liked: !!mine.like, reposted: !!mine.repost, picker: picker,
      onReply: () => openReply(post, onChange),
      onRepost: (btn) => repost(post, btn, onChange),
      onQuote: () => openQuote(post, onChange),
      onLike: (btn) => react(post, btn, onChange, LIKE_KEY),
    });
  }

  // Cards drawn before the context came, which says who may import.
  let drawnEarly = [];
  function contextKnown() {
    const early = drawnEarly;
    drawnEarly = [];
    if (ctx.can_import !== hints.can_import) early.forEach((redraw) => redraw());
  }
  // old: the post's card so far, changed in place where possible (postCard).
  function renderPostCard(post, onChange, opts, old) {
    if (post.deleted) return el("div", { class: "post-card post-gone muted", text: "You deleted this post." });
    if (!ctx) drawnEarly.push(onChange);
    if (post.lookup) {
      const lookup = post.lookup;
      post.lookup = null;
      lookup.then((found) => { if (found) onChange(); });
    }
    const relations = [];
    // Not in a thread where the post it answers shows just above.
    if (post.in_reply_to && !(opts && opts.inThread)) {
      const hint = post.reply_hint_display_name || post.reply_hint_handle;
      relations.push(relationLine("↩", "reply to", hint || "", "", hint ? "'s post" : " a post", () => openThreadView(post.in_reply_to)));
    }
    const embeds = [];
    const x = post.external, q = post.quote, b = post.reposted_by;
    if (x) embeds.push(linkCard({ url: x.uri, title: x.title, description: x.description, thumb: x.thumb }));
    if (q) {
      embeds.push(quoteCard({
        avatar: q.author.avatar_url, name: q.author.display_name, handle: "@" + q.author.handle,
        time: q.created_at, html: q.content_html, onclick: () => openThreadView(q.uri),
      }));
    }
    return postCard({
      avatar: post.author.avatar_url, name: post.author.display_name, handle: "@" + post.author.handle,
      onAuthor: () => openAccountProfile(post.author.did || post.author.handle),
      repostedBy: b ? { avatar: b.avatar_url, name: b.display_name || b.handle, handle: "@" + b.handle, onclick: () => openAccountProfile(b.did || b.handle) } : null,
      time: post.created_at, url: post.url, openTitle: "Open on Bluesky",
      relations: relations, html: post.content_html, focused: !!(opts && opts.focused), embeds: embeds,
      onOpen: () => openThreadView(post.uri),
      media: (post.media || []).map((m) => ({
        type: m.type, url: m.url, full: m.full_url, description: m.description, poster: m.poster, aspect: m.aspect,
        start: m.type === "video" ? (video, fail) => playStream(video, m.url, fail) : null,
      })),
      actions: buttonsFor(post, onChange).concat([ownMenu(post, onChange), post.already_imported && !outsider && !bridge.absent
        ? postOpenInMatrix(matrixToUrl(post.matrix_room_id, post.matrix_event_id), post.just_imported)
        : known().can_import
          ? postAction("download", "Import to Matrix", (e) => importPost(post, e.currentTarget, onChange)) : null]),
    }, old);
  }

  // Bluesky's videos are HLS streams: hls.js plays them, loaded with the
  // first one played. Without it (iOS), the browser plays HLS itself.
  let hlsLoad = null;
  function loadHls() {
    if (!hlsLoad) {
      hlsLoad = new Promise((resolve, reject) => {
        const script = el("script", { src: (BUNDLED ? "" : "/widget/") + "hls.js?v=/*HLS_VERSION*/" });
        script.onload = () => window.Hls ? resolve(window.Hls) : reject(new Error("hls.js didn't load"));
        script.onerror = () => { script.remove(); reject(new Error("hls.js didn't load")); };
        document.head.appendChild(script);
      });
      hlsLoad.catch(() => { hlsLoad = null; });
    }
    return hlsLoad;
  }
  async function playStream(video, url, fail) {
    const play = () => { const p = video.play(); if (p) p.catch(() => {}); };
    const native = () => {
      if (!video.canPlayType("application/vnd.apple.mpegurl")) { fail(); return; }
      video.addEventListener("error", fail, { once: true });
      video.src = url;
      play();
    };
    let Hls;
    try { Hls = await loadHls(); } catch (e) { native(); return; }
    if (!video.isConnected) return;
    if (!Hls.isSupported()) { native(); return; }
    // A higher first guess at the connection's speed than hls.js's own: most
    // videos are too short to start blurry and improve.
    const hls = new Hls({ maxBufferLength: 30, capLevelToPlayerSize: true, abrEwmaDefaultEstimate: 5000000 });
    // A video taken off the page (another section opened) stops loading.
    const gone = new MutationObserver(() => { if (!video.isConnected) stop(); });
    function stop() { gone.disconnect(); hls.destroy(); }
    gone.observe(document.body, { childList: true, subtree: true });
    let recovered = false;
    hls.on(Hls.Events.ERROR, (_, data) => {
      if (!data.fatal) return;
      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !recovered) { recovered = true; hls.recoverMediaError(); return; }
      stop();
      fail();
    });
    hls.loadSource(url);
    hls.attachMedia(video);
    play();
  }

  let homeState = null;
  let refreshHome = null; // redraws the Home feed on screen
  let refreshHomeMenu = null; // and its menu, once ctx is there
  let feedCatalog = null;

  // -- feed picker: the built-in feeds, suggested feeds, and the user's own
  // added feeds, kept in this browser and, for the user, on the bridge
  // (syncPrefs), so they come along to any app or device. ------------------------

  const BROWSE_FEEDS_STORAGE_KEY = "bluesky-bridge-browse-feeds";
  const BROWSE_CHOICE_STORAGE_KEY = "bluesky-bridge-browse-feed";

  function loadUserFeeds() {
    try {
      const raw = localStorage.getItem(BROWSE_FEEDS_STORAGE_KEY);
      const arr = raw ? JSON.parse(raw) : [];
      return Array.isArray(arr) ? arr.filter((f) => f && typeof f.uri === "string" && f.uri.indexOf("at://") === 0) : [];
    } catch (e) { return []; }
  }
  function keepUserFeeds(list) {
    try { localStorage.setItem(BROWSE_FEEDS_STORAGE_KEY, JSON.stringify(list)); } catch (e) {}
  }
  function saveUserFeeds(list) {
    keepUserFeeds(list);
    prefChanged("feeds");
  }
  syncedPref("feeds", loadUserFeeds, (v) => keepUserFeeds(Array.isArray(v) ? v : []), (v) => !v.length);
  // The list as the bridge keeps it, in the menu on Home.
  function feedsSynced() {
    if (homeState && refreshHomeMenu && currentTab === "home" && !profileView && !threadView && !createIdentityView) refreshHomeMenu();
  }
  function addUserFeed(feed) {
    const list = loadUserFeeds().filter((f) => f.uri !== feed.uri);
    list.push({ uri: feed.uri, display_name: feed.display_name, avatar_url: feed.avatar_url || null });
    saveUserFeeds(list);
  }
  function removeUserFeed(uri) {
    saveUserFeeds(loadUserFeeds().filter((f) => f.uri !== uri));
  }
  function loadFeedChoice() {
    try { return localStorage.getItem(BROWSE_CHOICE_STORAGE_KEY) || "discover"; } catch (e) { return "discover"; }
  }
  function saveFeedChoice(feed) {
    try { localStorage.setItem(BROWSE_CHOICE_STORAGE_KEY, feed); } catch (e) {}
  }

  // The built-in feeds, the user's own, suggested ones, then "Add feed".
  function feedOptions(selected, onAdded) {
    const seen = new Set();
    const options = ((feedCatalog && feedCatalog.builtin) || [
      { id: "following", label: "Following", available: known().has_profile !== false },
      { id: "discover", label: "Discover", available: true },
    ]).map((f) => {
      seen.add(f.id);
      const available = f.available || (f.id === "following" && !!actingRemote());
      return { value: f.id, label: f.label, note: available ? "" : "needs a Bluesky identity" };
    });
    const own = loadUserFeeds().filter((f) => !seen.has(f.uri)).map((f) => { seen.add(f.uri); return { value: f.uri, label: f.display_name || f.uri }; });
    const suggested = ((feedCatalog && feedCatalog.suggested) || []).filter((f) => !seen.has(f.uri)).map((f) => {
      seen.add(f.uri);
      return { value: f.uri, label: f.display_name, note: f.creator_handle ? "by @" + f.creator_handle : "" };
    });
    if (selected && !seen.has(selected)) options.push({ value: selected, label: selected });
    if (own.length) own[0].heading = "Your feeds";
    if (suggested.length) suggested[0].heading = "Suggested feeds";
    return options.concat(own, suggested, [{ value: "__add__", label: "Add feed…", separated: true, action: () => openAddFeedModal(onAdded) }]);
  }

  function openAddFeedModal(onAdded, initial) {
    const body = modalBody("Add a feed");
    const input = el("input", { type: "text", placeholder: "https://bsky.app/profile/…/feed/…", value: initial || "" });
    const error = errorBox();
    const preview = el("div", { class: "section" });
    body.appendChild(el("div", { class: "sub", text: "Paste a feed's link from bsky.app (or its at:// address)." }));
    function lookUp(btn) {
      const value = input.value.trim();
      if (!value) return;
      error.hide();
      preview.innerHTML = "";
      if (btn) btn.disabled = true;
      loadFeedInfo(value)
        .then((feed) => {
          preview.appendChild(el("div", { class: "list-item" }, [
            avatarEl(feed.avatar_url, feed.display_name),
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: feed.display_name }),
              el("div", { class: "handle", text: feed.creator_handle ? "by @" + feed.creator_handle : feed.uri }),
              feed.description ? el("div", { class: "handle", text: feed.description }) : null,
            ]),
            primaryButton("Add", () => {
              addUserFeed(feed);
              closeModal();
              toast("Added " + feed.display_name + ".", true);
              onAdded(feed.uri);
            }),
          ]));
        })
        .catch((e) => error.show(e.message))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") lookUp(null); });
    body.appendChild(el("div", { class: "row" }, [field("Feed", input), plainButton("Look up", (e) => lookUp(e.currentTarget))]));
    body.appendChild(error);
    body.appendChild(preview);
    openModal(body);
    setTimeout(() => input.focus(), 0);
    if (initial) lookUp(null);
  }

  function renderAccountResults(container, accounts) {
    accounts.forEach((a) => {
      container.appendChild(el("div", {
        class: "list-item clickable", onclick: () => openAccountProfile(a.did || a.handle),
      }, [
        avatarEl(a.avatar_url, a.display_name),
        el("div", { class: "meta" }, [
          el("div", { class: "name", text: a.display_name }),
          el("div", { class: "handle", text: "@" + a.handle }),
        ]),
      ]));
    });
  }

  function newHomeState(feed) {
    return { feed: feed, cursor: "", posts: [], loading: false, done: false, failed: null, needsProfile: false, scrollY: 0 };
  }

  function renderHomeTimeline(app) {
    if (!homeState) homeState = newHomeState(loadFeedChoice());
    const state = homeState;

    const search = searchField("Search accounts and posts, or paste a bsky.app link", () => runSearch());
    const searchInput = search.input;
    const searchResults = el("div");
    function switchToFeed(f) {
      homeState = newHomeState(f); // a page of the old feed still loading goes nowhere
      saveFeedChoice(f);
      render();
    }
    const feedSelect = dropdown(feedOptions(state.feed, switchToFeed), state.feed, switchToFeed, "Feed");
    refreshHomeMenu = () => feedSelect.setOptions(feedOptions(state.feed, switchToFeed));
    function loadCatalog() {
      if (!feedCatalog) loadFeedCatalog(state.feed).then((data) => { feedCatalog = data; feedSelect.setOptions(feedOptions(state.feed, switchToFeed)); }).catch(() => {});
    }
    loadCatalog();

    async function runSearch() {
      const q = searchInput.value.trim();
      if (!q) return;
      searchResults.innerHTML = "";
      if (/^(https?:\/\/|at:\/\/)/i.test(q)) {
        searchInput.value = "";
        if (/\/feed\/|app\.bsky\.feed\.generator/.test(q)) { openAddFeedModal(switchToFeed, q); return; }
        if (/\/post\/|app\.bsky\.feed\.post/.test(q)) { openThreadView(q); return; }
        const m = q.match(/\/profile\/([^/?#]+)/);
        if (m) { openAccountProfile(decodeURIComponent(m[1])); return; }
        toast("That isn't a Bluesky post, profile or feed link.", false);
        return;
      }
      searchResults.appendChild(el("div", { class: "muted", text: "Searching…" }));
      try {
        const data = await loadSearch(q);
        searchResults.innerHTML = "";
        if (data.accounts.length) {
          searchResults.appendChild(el("h2", { text: "Accounts" }));
          renderAccountResults(searchResults, data.accounts);
        }
        if (data.posts.length) {
          searchResults.appendChild(el("h2", { text: "Posts" }));
          const box = el("div", { class: "feed section" });
          data.posts.forEach((p) => box.appendChild(renderLiveCard(p)));
          searchResults.appendChild(box);
        } else if (data.posts_need_profile) {
          searchResults.appendChild(el("div", { class: "muted", text: "Searching posts needs a Bluesky identity here." }));
        }
        if (!data.accounts.length && !data.posts.length) {
          searchResults.appendChild(el("div", { class: "muted", text: "Nothing found." }));
        }
        searchResults.appendChild(el("div", { class: "row" }, [
          plainButton("Clear results", () => { searchResults.innerHTML = ""; searchInput.value = ""; }),
        ]));
      } catch (err) {
        searchResults.innerHTML = "";
        if (err.undecided) searchResults.appendChild(loadFailed(err, runSearch)); else toast(err.message, false);
      }
    }
    const browseRow = [feedSelect];
    if (loadUserFeeds().some((f) => f.uri === state.feed)) {
      browseRow.push(dangerButton("Remove", withConfirm("Remove this feed from your list?", () => {
        removeUserFeed(state.feed);
        switchToFeed("discover");
      })));
    }
    app.appendChild(el("div", { class: "row" }, [search, primaryButton("Go", runSearch)]));
    app.appendChild(searchResults);
    app.appendChild(el("div", { class: "row" }, browseRow));

    const feed = el("div", { class: "feed" });
    app.appendChild(feed);
    const sentinel = el("div");
    app.appendChild(sentinel);

    const cards = new Map();
    function feedNodes() {
      const nodes = [];
      if (state.needsProfile) {
        nodes.push(el("div", { class: "placeholder" }, [
          el("div", { class: "sub", text: "The Following feed needs a Bluesky identity here." }),
          primaryButton("Get one", openProfileTab),
        ]));
        return nodes;
      }
      if (!state.posts.length && !state.loading && !state.failed) {
        nodes.push(el("div", { class: "placeholder", text: "Nothing to show yet." }));
        return nodes;
      }
      state.posts.forEach((p) => {
        const onChange = () => { cards.set(p, renderPostCard(p, onChange, null, cards.get(p))); renderFeedList(); };
        if (!cards.has(p)) cards.set(p, renderPostCard(p, onChange));
        nodes.push(cards.get(p));
      });
      if (state.loading && !sessionId && !bridge.absent && ((state.feed === "following" && !actingRemote()) || permission.choice(SOURCES) !== true)) nodes.push(connectingNode());
      else if (state.loading) { for (let i = 0; i < 3; i++) nodes.push(skeletonCard()); }
      else if (state.failed) nodes.push(loadFailed(state.failed, retryLoad));
      return nodes;
    }
    function renderFeedList() { syncChildren(feed, feedNodes()); }
    refreshHome = renderFeedList;
    function retryLoad() { state.failed = null; loadMore(); loadCatalog(); }
    // Answered meanwhile, in Settings.
    if (state.failed && state.failed.undecided && state.failed.answered()) state.failed = null;

    async function loadMore() {
      if (state.loading || state.done || state.failed) return;
      state.loading = true;
      renderFeedList();
      try {
        const data = await loadPage(() => loadTimeline(state.feed, state.cursor));
        state.needsProfile = !!data.needs_profile;
        state.cursor = data.cursor || "";
        state.done = !data.cursor;
        const seenUris = new Set(state.posts.map((p) => p.uri));
        state.posts = state.posts.concat(data.posts.filter((p) => {
          if (seenUris.has(p.uri)) return false;
          seenUris.add(p.uri);
          return true;
        }));
      } catch (e) {
        state.failed = e;
      } finally {
        state.loading = false;
        if (state === homeState) refreshHome();
      }
    }

    renderFeedList();

    function restoreScroll() {
      if (!state.scrollY) return;
      requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, state.scrollY)));
    }
    if (!state.posts.length) {
      loadMore().then(restoreScroll);
    } else {
      restoreScroll();
    }

    if (window.__homeScrollHandler) window.removeEventListener("scroll", window.__homeScrollHandler);
    window.__homeScrollHandler = () => { if (!mobileMenuOpen) state.scrollY = window.scrollY; }; // the phone menu hides the page
    window.addEventListener("scroll", window.__homeScrollHandler);

    if (window.__timelineObserver) window.__timelineObserver.disconnect();
    window.__timelineObserver = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMore(); });
    window.__timelineObserver.observe(sentinel);
  }

  // -- full-page profile (your own, or any account) ----------------------------------

  function renderProfilePostFeed(page, actor) {
    const feed = el("div", { class: "feed" }, [el("div", { class: "spinner", role: "status", "aria-label": "Loading posts" })]);
    const sentinel = el("div");
    page.appendChild(el("div", { class: "profile-body" }, [feed, sentinel]));
    let cursor = "", loading = false, done = false, failure = null, first = true;
    function loadMorePosts(retry) {
      if (loading || done || (failure && !retry)) return;
      loading = true;
      if (failure) { failure.remove(); failure = null; }
      loadPage(() => loadProfilePosts(actor, cursor))
        .then((data) => {
          if (first) { feed.innerHTML = ""; first = false; }
          if (!data.posts.length && !cursor) feed.appendChild(el("div", { class: "muted", text: "No posts yet." }));
          data.posts.forEach((post) => feed.appendChild(renderLiveCard(post)));
          cursor = data.cursor || "";
          done = !cursor;
        })
        .catch((e) => {
          if (first) { feed.innerHTML = ""; first = false; }
          failure = loadFailed(e, () => loadMorePosts(true));
          feed.appendChild(failure);
        })
        .finally(() => { loading = false; });
    }
    loadMorePosts();
    const observer = new IntersectionObserver((entries) => { if (entries[0].isIntersecting) loadMorePosts(); });
    observer.observe(sentinel);
  }

  function openImportFollowsModal() {
    const handleInput = el("input", { type: "text", placeholder: "your-old-account.bsky.social" });
    const fileInput = el("input", { type: "file", accept: ".csv,.txt,text/plain,text/csv" });
    const body = modalBody("Import follows");
    [
      el("div", { class: "sub", text: "Follow everyone another Bluesky account follows, your old account say." }),
      el("div", { class: "row" }, [
        field("Their handle", handleInput),
        primaryButton("Import their follows", (e) => {
          const handle = handleInput.value.trim();
          if (!handle) { toast("Enter a handle first.", false); return; }
          e.target.disabled = true;
          api("/widget/api/import_follows_from", { method: "POST", body: { handle: handle } })
            .then(() => { toast("Importing. A summary will be posted in your Notifications Room when it's done.", true); closeModal(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { e.target.disabled = false; });
        }),
      ]),
      el("div", { class: "sub", text: "Or a file listing handles, DIDs or bsky.app profile links, one per line." }),
      el("div", { class: "row" }, [fileInput]),
      modalActions([
        primaryButton("Import file", async (e) => {
          const file = fileInput.files[0];
          if (!file) { toast("Choose a file first.", false); return; }
          e.target.disabled = true;
          try {
            const result = await api("/widget/api/import_follows", {
              method: "POST", headers: { "Content-Type": "text/plain" }, raw: file,
            });
            toast("Importing " + result.count + " follows. A summary will be posted in your Notifications Room when it's done.", true);
            closeModal();
          } catch (err) {
            toast(err.message, false);
          } finally {
            e.target.disabled = false;
          }
        }),
      ]),
    ].forEach((node) => body.appendChild(node));
    openModal(body);
  }

  function openAccountProfile(actor) {
    if (!actor) return;
    clearOverlays();
    profileView = { actor: actor };
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function openThreadView(uri) {
    if (!uri) return;
    clearOverlays();
    threadView = { uri: uri };
    mobileMenuOpen = false;
    render();
    window.scrollTo(0, 0);
  }

  function uploadImage(path, file) {
    return api(path, { method: "POST", headers: { "Content-Type": file.type || "application/octet-stream" }, raw: file });
  }

  // -- without a profile -----------------------------------------------------------

  const REPOSITORY = "https://github.com/Haven-Organization/matrix-appservice-atproto";
  function openProfileTab() { currentTab = "profile"; clearOverlays(); mobileMenuOpen = false; render(); }
  let myAvatar = null;
  function loadMyAvatar() {
    if (!myAvatar) {
      myAvatar = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_avatar"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myAvatar;
  }
  let myBanner = null;
  function loadMyBanner() {
    if (!myBanner) {
      myBanner = bridge.absent ? Promise.resolve("") : fetch(bridge.url("/widget/api/my_banner"), { headers: { Authorization: "Bearer " + sessionId } })
        .then((res) => res.ok ? res.blob().then((data) => URL.createObjectURL(data)) : "").catch(() => "");
    }
    return myBanner;
  }
  function renderNoProfile(app, options) {
    const p = ctx.profile;
    app.appendChild(profileAd(Object.assign({
      network: "Bluesky", name: p.display_name, handle: p.handle, avatar: loadMyAvatar(), access: p.access, problem: p.problem, custom: p.custom,
      domain: ctx.domain, server: (ctx.matrix_user_id || ctx.user || "").replace(/^[^:]*:/, ""), pitch: "With a Bluesky bridge, you can post to Matrix and Bluesky all with one account.", repository: REPOSITORY,
    }, options)));
  }

  function openCustomProfile() {
    const body = modalBody("Choose another name");
    const error = errorBox();
    const input = el("input", { type: "text", placeholder: "name" });
    const create = primaryButton("Create Profile", (e) => {
      if (!input.value.trim()) { error.show("Choose a name first."); return; }
      error.hide();
      const btn = e.currentTarget;
      btn.disabled = true;
      api("/widget/api/create_profile", { method: "POST", body: { custom_id: input.value.trim() } })
        .then((data) => {
          if (!data.created) { error.show((data.messages || []).join(" ") || "Couldn't create a profile."); return; }
          toast("Profile created.", true);
          closeModal();
          return loadContext();
        })
        .catch((err) => error.show(err.message))
        .finally(() => { btn.disabled = false; });
    });
    body.appendChild(el("div", { class: "sub", text: "Letters, numbers and hyphens. Your handle will be @name." + ctx.domain + ", registered publicly and permanently." }));
    body.appendChild(el("div", { class: "row" }, [input]));
    body.appendChild(error);
    body.appendChild(modalActions([plainButton("Cancel", closeModal), create]));
    openModal(body);
    setTimeout(() => input.focus(), 0);
  }

  // A bridge new enough for it (ctx.profile.create_v2): name, room, sync and
  // looks in one dialog. With an identity already, only its room is made.
  function openCreateProfile() {
    createProfileModal({
      network: "Bluesky", ctx: ctx, custom: !!ctx.profile.custom && !ctx.has_profile, api: api, myAvatar: loadMyAvatar(), myBanner: loadMyBanner(), done: loadContext,
      warning: ctx.has_profile ? "" : "Your Bluesky identity is registered publicly and permanently.",
      placeholder: "name", hint: "Letters, numbers and hyphens. Your handle will be @{name}." + ctx.domain + ".",
    });
  }

  function renderOwnProfileTab(app) {
    if (!ctx.can_import) {
      if (ctx.profile.create_v2) { renderNoProfile(app, { onCreate: openCreateProfile }); return; }
      renderNoProfile(app, { onDefault: withConfirm(
        ctx.has_profile ? "Create your Profile Room?" : "Create your Bluesky identity? It is registered publicly and permanently.",
        (btn) => doAction("/widget/api/create_profile", {}, btn)), onCustom: openCustomProfile });
      return;
    }
    const page = bleedPage(null);
    page.appendChild(loadingNote());
    app.appendChild(page);

    function refresh() {
      return api("/widget/api/profile").then((s) => { identityState.profile = s; renderSidebar(); renderOwn(s); });
    }
    function afterUpload(promise, what) {
      promise.then(() => { toast(what + " updated.", true); return refresh(); }).catch((err) => toast(err.message, false));
    }
    function renderOwn(s) {
      page.innerHTML = "";
      const extra = [];
      if (!s.indexed) {
        extra.push(el("div", { class: "sub", text: "Bluesky doesn't show this account yet. It appears once your first post or profile change reaches the network." }));
      }
      if (!s.room_id) extra.push(el("div", { class: "sub", text: "Link a Profile Room (Settings) to edit your profile." }));
      extra.push(el("div", { class: "row" }, [
        s.room_id ? small(primaryButton("Edit profile", () => openEditProfile(s, refresh))) : null,
        s.room_id ? small(linkButton("Open your Profile Room", matrixToUrl(s.room_id, null))) : null,
      ]));
      extra.push(el("a", { href: s.url, target: "_blank", rel: "noopener", text: "View on Bluesky" }));
      page.appendChild(profileHeader({
        banner: s.banner_url,
        onBanner: s.room_id ? (file) => afterUpload(uploadImage("/widget/api/upload_banner?room_id=" + encodeURIComponent(s.room_id), file), "Banner") : null,
        avatar: s.avatar_url,
        onAvatar: s.room_id ? (file) => afterUpload(uploadImage("/widget/api/upload_avatar", file), "Avatar") : null,
        name: s.display_name || s.handle, handle: "@" + s.handle, bio: s.bio_html, extra: extra,
        top: [el("div", { class: "profile-stats" }, [
          el("div", { class: "profile-stat", text: "Followers: " + s.followers_count }),
          el("div", { class: "profile-stat clickable", text: "Following: " + s.follows_count, title: "Following", onclick: openFollowingList }),
          el("div", { class: "profile-stat", text: "Posts: " + s.posts_count }),
        ])],
      }));
      const more = el("div", { class: "profile-body" });
      renderIdentitiesCard(more);
      page.appendChild(more);
      if (s.indexed) renderProfilePostFeed(page, s.did);
    }
    refresh().catch(() => {
      page.innerHTML = "";
      page.appendChild(loadingNote("Couldn't load your profile."));
    });
  }

  // Every identity of the user's, the active one marked, as "]id list".
  function renderIdentitiesCard(page) {
    const list = el("div", { class: "list" });
    identities().forEach((i) => {
      const who = "@" + i.handle;
      list.appendChild(el("div", { class: "list-item" }, [
        el("div", { class: "meta" }, [
          el("div", { class: "name wrap" }, [el("span", { text: who }), i.active ? badge("active", true) : null]),
          el("div", { class: "note", text: "Identity " + i.number + (i.has_profile_room ? "" : " · no Profile Room") }),
        ]),
        i.active ? null : small(plainButton("Switch", (e) => switchIdentity(i, e.currentTarget))),
        i.profile_room ? small(linkButton("Open room", matrixToUrl(i.profile_room, null))) : null,
        i.profile_room ? moreMenu([
          { label: "Unlink profile", danger: true, confirm: unlinkProfile(who), run: (btn) => roomAction("/widget/api/unlink_profile", i.profile_room, null, btn, loadContext) },
          { label: "Delete profile", danger: true, confirm: deleteProfile(who), run: (btn) => roomAction("/widget/api/delete_profile", i.profile_room, null, btn, loadContext) },
        ], who + " actions") : null,
      ]));
    });
    const children = [el("div", { class: "sub", text: "Your active identity is the one that posts, follows and replies for you outside your Profile Rooms. In a Profile Room, that room's identity does." }), list];
    if (canCreateMore()) children.push(el("div", { class: "row" }, [plainButton("New identity", openCreateIdentity)]));
    page.appendChild(section("Your identities", children));
  }

  function openEditProfile(s, onSaved) {
    const nameInput = el("input", { type: "text", value: s.room_name || "", maxlength: "64" });
    const bioInput = el("textarea", { rows: "3", maxlength: "256" });
    bioInput.value = s.room_topic || "";
    const body = modalBody("Edit profile");
    [
      el("div", { class: "sub", text: "Your display name and bio are your Profile Room's name and topic." }),
      el("div", { class: "row" }, [field("Display name", nameInput)]),
      el("div", { class: "row" }, [field("Bio", bioInput)]),
      modalActions([
        plainButton("Cancel", closeModal),
        primaryButton("Save", (e) => {
          const btn = e.currentTarget;
          btn.disabled = true;
          api("/widget/api/profile", { method: "POST", body: { display_name: nameInput.value, bio: bioInput.value } })
            .then(() => { toast("Profile updated.", true); closeModal(); return onSaved(); })
            .catch((err) => toast(err.message, false))
            .finally(() => { btn.disabled = false; });
        }),
      ]),
    ].forEach((node) => body.appendChild(node));
    openModal(body);
  }

  function renderProfilePage(app, view) {
    const page = bleedPage(() => { profileView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    function profileAction(path, p, btn) {
      if (btn) btn.disabled = true;
      return api(path, { method: "POST", body: { handle: p.handle || p.did } })
        .then(() => { toast("Done.", true); return refresh(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { if (btn) btn.disabled = false; });
    }
    function renderAccount(p) {
      content.innerHTML = "";
      const top = [];
      const other = ctx.has_profile && !p.is_self && !p.is_local;
      if (p.is_self || p.is_local) top.push(badge(p.is_self ? "You" : "On this server", true));
      if (p.room_id) top.push(small(linkButton("View on Matrix", matrixToUrl(p.room_id, null))));
      if (other) {
        top.push(small(plainButton("Chat", (e) => profileAction("/widget/api/chat", p, e.currentTarget))));
        top.push(small(p.is_following
          ? dangerButton("Unfollow", (e) => profileAction("/widget/api/unfollow", p, e.currentTarget))
          : primaryButton("Follow", (e) => profileAction("/widget/api/follow", p, e.currentTarget))));
        if (p.room_id && ctx.is_admin) top.push(moreMenu([{ label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", p.room_id, null, btn) }], "More"));
      }
      const extra = [el("div", { class: "sub", text: p.followers_count + " followers · " + p.follows_count + " following · " + p.posts_count + " posts" })];
      if (other) {
        extra.push(el("div", { class: "row" }, [
          small(p.is_blocked
            ? plainButton("Unblock", (e) => profileAction("/widget/api/unblock", p, e.currentTarget))
            : dangerButton("Block", withConfirm(
                "Block @" + p.handle + "? This also unfollows them.",
                (btn) => profileAction("/widget/api/block", p, btn)
              ))),
        ]));
        if (p.room_id && (p.is_following || ctx.is_admin)) {
          extra.push(el("div", { class: "row" }, backfillItems(p.room_id).filter(Boolean).map((it) => small(plainButton(it.label.replace("…", ""), (e) => it.run(e.currentTarget))))));
        }
      }
      extra.push(el("a", { href: p.url, target: "_blank", rel: "noopener", text: "View on Bluesky" }));
      content.appendChild(profileHeader({
        banner: p.banner_url, avatar: p.avatar_url, name: p.display_name, handle: "@" + p.handle, bio: p.bio_html, top: top, extra: extra,
      }));
      renderProfilePostFeed(content, p.did);
    }
    function refresh() {
      return loadProfile(view.actor).then((p) => { renderAccount(p); return p; });
    }
    refresh().catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that profile.", render));
    });
  }

  // -- thread view (ancestors up to the root, the post, its replies) -------

  function renderThreadPage(app, view) {
    const page = bleedPage(() => { threadView = null; render(); });
    const content = el("div", {}, [loadingNote()]);
    page.appendChild(content);
    app.appendChild(page);

    loadThread(view.uri).then((data) => {
      content.innerHTML = "";
      if (!data.post) { content.appendChild(loadingNote("Couldn't load that post.")); return; }
      content.appendChild(threadLayout(
        (data.ancestors || []).map((p, i) => renderLiveCard(p, { inThread: i > 0 })),
        renderLiveCard(data.post, { focused: true, inThread: (data.ancestors || []).length > 0 }),
        sentReplyCards(data.post.uri, data.replies).concat((data.replies || []).map((reply) => ({ post: renderLiveCard(reply, { inThread: true }), answer: reply.op_reply ? renderLiveCard(reply.op_reply, { inThread: true }) : null })))));
    }).catch((e) => {
      content.innerHTML = "";
      content.appendChild(pageFailed(e, "Couldn't load that thread.", render));
    });
  }

  function openFollowingList() {
    const body = modalBody("Following");
    const content = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    body.appendChild(content);
    openModal(body);
    function load() {
      api("/widget/api/following").then((data) => {
        content.innerHTML = "";
        content.appendChild(el("div", { class: "sub", text: "Accounts followed through this bridge." }));
        content.appendChild(el("div", { class: "row" }, [small(plainButton("Import Follows", () => openImportFollowsModal()))]));
        if (!data.following.length) { content.appendChild(el("div", { class: "muted", text: "Not following anyone yet." })); return; }
        content.appendChild(el("div", { class: "list" }, data.following.map((f) =>
          el("div", { class: "list-item" }, [
            el("span", { class: "grow name clickable", text: "@" + f.handle, onclick: () => { closeModal(); openAccountProfile(f.did); } }),
            small(plainButton("Unfollow", (e) => doAction("/widget/api/unfollow", { handle: f.did }, e.currentTarget).then(load))),
          ])
        )));
      }).catch(() => { content.innerHTML = ""; content.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }
    load();
  }

  // -- Room recovery -------------------------------------------------------

  const _RECOVERY_ROWS = [
    { kind: "profile", label: "Profile Room" },
    { kind: "notifications", label: "Notifications Room" },
    { kind: "space", label: "Space" },
  ];

  // What else there is to do with one of these rooms.
  function recoveryMenu(row, info, reload) {
    const replace = (question) => ({ label: "Replace room", confirm: question, run: (btn) => roomAction("/widget/api/replace_room", info.room_id, null, btn, reload) });
    if (row.kind === "profile" && info.status === "not_created") {
      return moreMenu([{ label: "Link a room", run: (btn) => rooms.pick("Link a room", "What you post in it is then published on Bluesky, and its name, topic and avatar become your profile's. You and the bot have to be in it.")
        .then((room) => room && confirmDialog({ title: "Make " + (room.name || "this room") + " your Profile Room?", button: "Make it my Profile Room", points: [
          "Everything you post there from then on is published publicly on Bluesky.",
          "Its name, topic and avatar become your Bluesky profile's.",
        ] }).then((yes) => { if (yes) roomAction("/widget/api/link_profile", room.room_id, null, btn, () => loadContext().then(reload)); })) }], row.label + " actions");
    }
    if (row.kind === "space" && info.room_id) return moreMenu([replaceSpace("/widget/api/replace_space", {}, reload)], row.label + " actions");
    if (info.status !== "open") return null;
    if (row.kind === "profile") {
      return moreMenu([
        replace(REPLACE_ROOM),
        { label: "Unlink profile", danger: true, confirm: unlinkProfile(info.identity), run: (btn) => roomAction("/widget/api/unlink_profile", info.room_id, null, btn, () => loadContext().then(reload)) },
        { label: "Delete profile", danger: true, confirm: deleteProfile(info.identity), run: (btn) => roomAction("/widget/api/delete_profile", info.room_id, null, btn, reload) },
      ], row.label + " actions");
    }
    if (row.kind === "notifications") return moreMenu([replace(REPLACE_NOTIFICATIONS)], row.label + " actions");
    return null;
  }

  function renderRoomRecoveryCard(app) {
    const list = el("div", { class: "list" }, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Room recovery" }),
      el("div", { class: "sub", text: "Locked out of one of these? Re-invite yourself. Each one's … menu has advanced options for managing it." }),
      list,
    ]));

    function load() {
      api("/widget/api/recovery_rooms").then((data) => {
        list.innerHTML = "";
        _RECOVERY_ROWS.forEach((row) => {
          const info = data[row.kind] || { room_id: null, status: "not_created" };
          const meta = el("div", { class: "meta" }, [
            el("div", { class: "name", text: row.label }),
            info.identity ? el("div", { class: "note", text: "For " + info.identity }) : null,
            info.room_id ? el("div", { class: "mono muted", text: info.room_id }) : null,
          ]);
          let actionBtn;
          if (info.status === "open") {
            actionBtn = linkButton("Open", matrixToUrl(info.room_id, null));
          } else if (info.status === "not_created") {
            actionBtn = plainButton("Not Created");
            actionBtn.disabled = true;
          } else {
            actionBtn = plainButton("Rejoin", (e) => {
              e.target.disabled = true;
              api("/widget/api/rejoin_room", { method: "POST", body: { kind: row.kind } })
                .then(() => { toast("Invited, check your rooms.", true); load(); })
                .catch((err) => { toast(err.message, false); e.target.disabled = false; });
            });
          }
          list.appendChild(el("div", { class: "list-item" }, [meta, small(actionBtn), recoveryMenu(row, info, load)]));
        });
      }).catch(() => {
        list.innerHTML = "";
        list.appendChild(el("div", { class: "muted", text: "Couldn't load." }));
      });
    }
    load();
  }

  // -- Settings ---------------------------------------------------------------

  // Settings, without a bridge: the room the Repost button posts to, the
  // profile room unless another is picked (repostRoomId). With a bridge
  // it's always the Profile Room, whose reposts the bridge sends out.
  function renderRepostRoomCard(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Default Repost Room" }),
      el("div", { class: "sub", text: "Reposts go to your profile room, or to the room you pick here instead." }),
    ]);
    const line = el("div", { class: "muted", text: "Loading\u2026" });
    const buttons = el("div", { class: "row" });
    card.appendChild(line);
    card.appendChild(buttons);
    app.appendChild(card);
    async function fill() {
      await askPostCaps();
      const rooms = await postableRooms(ctx.matrix_user_id).catch(() => []);
      const chosen = repostRoomId() && rooms.find((r) => r.room_id === repostRoomId());
      const profile = ownProfileRoom(rooms, ctx.matrix_user_id);
      line.textContent = chosen ? "Reposting to " + chosen.name + "."
        : profile ? "Reposting to your profile room, " + profile.name + " (the default)."
        : "You have no profile room: pick a room for reposts.";
      buttons.replaceChildren(...[
        plainButton(chosen ? "Change room" : "Choose a room", () => chooseRepostRoom(() => fill())),
        chosen ? plainButton("Reset to default", () => { setRepostRoom(""); toast("Reposts go to your profile room again.", true); fill(); }) : null,
      ].filter(Boolean));
    }
    fill();
  }

  function renderSettingsTab(app) {
    if (!ctx.has_profile) { // only what's for anyone browsing
      renderShareTargetCard(app);
      if (inMatrixOnly()) renderRepostRoomCard(app);
      renderSourcesCard(app);
      return;
    }
    app.appendChild(pillTabs([
      { label: "General", icon: "settings", active: settingsSubTab === "general", onclick: () => { settingsSubTab = "general"; render(); } },
      { label: "Notifications", icon: "notifications", active: settingsSubTab === "notifications", onclick: () => { settingsSubTab = "notifications"; render(); } },
    ]));
    if (settingsSubTab === "notifications") renderNotificationSettings(app);
    else renderGeneralSettings(app);
  }

  // Settings: where reposts and quotes go when the post buttons act as the
  // user's own account (picked from the sidebar, openAccounts).
  function renderShareTargetCard(app) {
    const current = actingRemote();
    if (!current || !inMatrixOnly()) return;
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Reposts and quotes" }),
      el("div", { class: "sub", text: "Where they go when you post as " + remoteProfile(current).handle + "." }),
      el("div", { class: "row" }, [dropdown([
        { value: "", label: "Ask each time" },
        { value: "network", label: "Bluesky only" },
        { value: "matrix", label: "Matrix only" },
        { value: "both", label: "Both" },
      ], shareTarget(), (v) => setShareTarget(v), "Reposts and quotes go to")]),
    ]));
  }

  // Settings > Notifications: which of the bot's notifications you get,
  // and whether they mention you. One toggle per preference, as "set".
  function renderNotificationSettings(app) {
    const card = el("div", { class: "section" }, [
      el("h2", { text: "Notifications" }),
      el("div", { class: "sub", text: "What the bot tells you about in your notifications room. The same settings as \"" + (ctx.command_prefix || "]") + "set\"." }),
      el("div", { class: "muted", text: "Loading…" }),
    ]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/notification_settings", 2, "Couldn't load your notification settings.");
  }

  // Settings > General: preferences that aren't about notifications.
  function renderPreferencesCard(app) {
    const card = el("div", { class: "section" }, [el("h2", { text: "Posting" })]);
    app.appendChild(card);
    renderToggles(card, "/widget/api/general_settings", 1, "Couldn't load your settings.");
  }

  // One toggle per preference, below the card's first ``keep`` nodes.
  function renderToggles(card, path, keep, failed) {
    function clear() { while (card.childNodes.length > keep) card.removeChild(card.lastChild); }
    function load() {
      api(path).then((data) => {
        clear();
        for (const s of data.settings) {
          card.appendChild(toggleRow(s.label, s.description, s.value, (on, input) => {
            input.disabled = true;
            api(path, { method: "POST", body: { key: s.key, value: on } })
              .then(() => toast("Done.", true))
              .catch((err) => { toast(err.message, false); input.checked = !on; })
              .finally(() => { input.disabled = false; });
          }));
        }
      }).catch((e) => {
        clear();
        card.appendChild(el("div", { class: "muted", text: e.message || failed }));
      });
    }
    load();
  }

  function renderSourcesCard(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Where posts come from" }),
      toggleRow("Load straight from Bluesky", "Faster, and Bluesky's public API sees your IP address. Off, " + (outsider ? "posts aren't shown." : "this bridge's server loads posts for you."),
        permission.choice(SOURCES) === true, (on) => permission.choose(SOURCES, on)),
    ]));
  }

  function renderGeneralSettings(app) {
    renderSourcesCard(app);
    renderShareTargetCard(app);
    if (actingRemote() && inMatrixOnly()) renderRepostRoomCard(app);
    renderPreferencesCard(app);
    renderRoomRecoveryCard(app);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Follows" }),
      el("div", { class: "sub", text: "Bring over who you follow from another Bluesky account, or from a file." }),
      el("div", { class: "row" }, [
        plainButton("Following list", openFollowingList),
        plainButton("Import follows", openImportFollowsModal),
      ]),
    ]));
  }

  // What is about a room, in one the user chooses: everything else is the
  // same wherever the widget is opened.
  const rooms = roomChooser({ api: api });

  // What is about a room runs in it: the bot answers there.
  function roomAction(path, roomId, body, btn, after) {
    if (btn) btn.disabled = true;
    return api(path, { method: "POST", body: Object.assign({ room_id: roomId }, body || {}) })
      .then(() => { toast("Done. The bot's answer is in that room.", true); if (after) after(); })
      .catch((e) => toast(e.message, false))
      .finally(() => { if (btn) btn.disabled = false; });
  }
  function backfillItems(roomId) {
    return [
      { label: "Backfill latest " + ctx.backfill_default_count + " posts", run: (btn) => roomAction("/widget/api/backfill", roomId, null, btn) },
      ctx.is_admin ? { label: "Backfill custom amount…", run: (btn) => askNumber("Backfill", "Number of posts").then((n) => { if (n) roomAction("/widget/api/backfill", roomId, { count: n }, btn); }) } : null,
    ];
  }
  // A space has no timeline for the bot to ask in, so this asks here.
  function replaceSpace(path, body, after) {
    return { label: "Replace space", confirm: { title: "Replace this space?", button: "Replace space", points: [
      "A new space is made, and every room in this one is moved into it, in the same order.",
      "This space is emptied and marked as replaced. The rooms themselves don't change.",
      "You're invited to the new space: accept the invite to see it.",
    ] }, run: (btn) => {
      btn.disabled = true;
      return api(path, { method: "POST", body: body })
        .then(() => { toast("Done. Accept the invite to the new space.", true); if (after) after(); })
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } };
  }
  // What each of these does, said before it is done (see confirmDialog).
  const ASKS_IN_ROOM = "The bot then asks you to confirm in the room. Nothing happens until you do.";
  const REPLACE_ROOM = { title: "Replace this room?", button: "Replace room", danger: true, text: "A new room takes this one's place. Nothing changes on Bluesky.", points: [
    "A new room is made for the same purpose, set up the way the bridge sets rooms up now, and linked to this one.",
    "This room is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Nobody is removed from it, and its history stays.",
    "For a Profile Room or an account's room, the other people of this server in it are invited to the new one too.",
    "A Profile Room shared with another bridge can't be replaced: that bridge would be left in the old one.",
    ASKS_IN_ROOM,
  ] };
  const REPLACE_NOTIFICATIONS = { title: "Replace your notifications room?", button: "Replace room", danger: true, points: [
    "A new notifications room is made, and the bot's notifications go there from then on.",
    "This one is closed off (tombstoned) and renamed to end in \"(Replaced\" and the date. Its history stays.",
    ASKS_IN_ROOM,
  ] };
  function unlinkProfile(who) {
    return { title: "Unlink " + (who || "this identity") + " from its Profile Room?", button: "Unlink", danger: true, points: [
      "Nothing posted in the room is published any more.",
      "Anyone with enough power in the room could then make it a different identity's Profile Room.",
      "Nothing is told to Bluesky or deleted: the handle, DID, posts, follows and followers all stay. You can link the identity to a room again later.",
      "Posts already made are still built from the room's messages, so keep the bot in it.",
      ASKS_IN_ROOM,
    ] };
  }
  function deleteProfile(who) {
    return { title: "Delete " + (who || "this identity") + "?", button: "Delete identity", danger: true, text: "This can't be undone.", points: [
      "Bluesky is told the account is deleted: the profile and every post disappear there, and the DID is retired for good.",
      "Its signing key, follows and all record of its posts are erased here, and the handle is freed.",
      "You're removed from the other rooms the bridge put you in (followed accounts, chats, notifications) and from your space.",
      "The Profile Room stays, renamed to end in \"(Deleted)\", for you to leave when you like.",
      "The bot lists all of this in the room and asks you to confirm there. Nothing happens until you do.",
    ] };
  }

  // -- Admin -----------------------------------------------------------------

  function renderAdminTab(app) {
    const tab = (id, label, iconName) => ({ label: label, icon: iconName, active: adminSubTab === id, onclick: () => { adminSubTab = id; render(); } });
    app.appendChild(pillTabs([
      tab("access", "Access", "key"), tab("identities", "Identities", "user-profile"), tab("rooms", "Rooms", "room"), tab("settings", "Settings", "settings"),
    ]));
    if (adminSubTab === "identities") renderAdminIdentitiesSubTab(app);
    else if (adminSubTab === "rooms") renderAdminRoomsSubTab(app);
    else if (adminSubTab === "settings") renderAdminSettingsSubTab(app);
    else renderAdminAccessSubTab(app);
  }

  // Grants, as "]allow", "]disallow" and "]allowed". A grant is full or
  // matrix-only (rooms only, nothing bridged); a ban outranks the user's
  // homeserver's grant.
  function renderAdminAccessSubTab(app) {
    const RULE_TYPES = ["mxid", "homeserver"];
    const typeSelect = dropdown(RULE_TYPES, "mxid", null, "Rule type");
    const tierSelect = dropdown(["full", "matrix-only"], "full", null, "Tier");
    // Which domain a grant puts new identities on: only shown when the
    // bridge has more than one; "" keeps a grant's stored domain.
    const domainSelect = dropdown([{ value: "", label: "Domain: keep" }], "", null, "Domain");
    domainSelect.classList.add("hidden");
    const valueInput = el("input", { type: "text", placeholder: "@user:example.org or example.org" });
    const statusLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function grantAction(path, body, btn) {
      return doAction(path, body, btn).then(loadGrants);
    }
    function loadGrants() {
      api("/widget/api/admin/grants").then((data) => {
        statusLine.textContent = "Third-party access is currently " + (data.third_party_access ? "ON" : "OFF") + ".";
        const hasDomains = (data.domains || []).length > 1;
        if (hasDomains) domainSelect.setOptions([{ value: "", label: "Domain: keep" }].concat(data.domains.map((d) => ({ value: d, label: d }))));
        domainSelect.classList.toggle("hidden", !hasDomains);
        list.innerHTML = "";
        if (!data.grants.length) { list.appendChild(el("div", { class: "muted", text: "No grants yet." })); return; }
        data.grants.forEach((g) => {
          const who = { rule_type: g.rule_type, value: g.value };
          const banned = g.tier === "banned";
          // Revoke (Unban on a ban) deletes the row outright (/admin/revoke),
          // so the user falls back to their homeserver's grant, if any.
          // Banning is the Disallow control's job.
          const button = plainButton(banned ? "Unban" : "Revoke", (e) => grantAction("/widget/api/admin/revoke", who, e.currentTarget));
          list.appendChild(el("div", { class: "list-item" }, [
            el("div", { class: "meta" }, [
              el("div", { class: "name", text: g.rule_type + ": " + g.value }),
              el("div", { class: "note", title: fullDateTime(g.granted_at), text: "tier: " + g.tier + (g.domain ? " · on " + g.domain : "") +
                " · granted by " + g.granted_by + (g.granted_at ? " · " + timeAgo(g.granted_at) : "") }),
            ]),
            small(button),
          ]));
        });
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Third-party access" }),
      el("div", { class: "sub", text: "Let a user or a whole homeserver use this bridge like a user of this server (full), or only join its rooms with no Bluesky identity and nothing they do bridged (matrix-only). A homeserver grant asks you to reply \"confirm\" in your notifications room first. Banning a user outranks their homeserver's grant. Revoke deletes a grant and Unban deletes a ban, so the user falls back to their homeserver's grant, if any; Disallow bans a user or removes a homeserver's grant." }),
      statusLine,
      el("div", { class: "row" }, [typeSelect, tierSelect, domainSelect]),
      el("div", { class: "row" }, [
        valueInput,
        primaryButton("Grant", (e) => {
          if (!valueInput.value.trim()) return;
          const body = { rule_type: typeSelect.value, value: valueInput.value.trim(), tier: tierSelect.value };
          if (domainSelect.value) body.domain = domainSelect.value;
          grantAction("/widget/api/admin/allow", body, e.target).then(() => { valueInput.value = ""; });
        }),
        // Acts on what is typed, so a user can be banned before they have a grant of their own.
        dangerButton("Disallow", (e) => {
          if (!valueInput.value.trim()) return;
          grantAction("/widget/api/admin/disallow", { rule_type: typeSelect.value, value: valueInput.value.trim() }, e.target)
            .then(() => { valueInput.value = ""; });
        }),
      ]),
      list,
    ]));
    loadGrants();
  }

  function renderAdminIdentitiesSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by handle, owner, DID…" });
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const filtered = allItems.filter((it) => {
        if (!q) return true;
        return (it.handle + " " + it.owner_matrix_id + " " + it.did + " " + (it.room_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " identities.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching identities." }));
        return;
      }
      filtered.forEach((it) => {
        const badges = [badge("profile", true)];
        if (!it.registered) badges.push(badge("not registered"));
        if (!it.active) badges.push(badge("inactive"));
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, badges.concat([el("span", { text: "@" + it.handle })])),
            el("div", { class: "note", text: "owner: " + it.owner_matrix_id + " · " + it.did + (it.room_id ? " · room: " + it.room_id : " · no Profile Room") }),
          ]),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Identities" }),
      el("div", { class: "sub", text: "Every Bluesky account this bridge hosts." }),
      el("div", { class: "row" }, [filterInput]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/identities").then((data) => {
      allItems = data.identities;
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  // An admin's actions on one of the bridge's rooms. Those the bot answers
  // in the room need them in it: "Invite me" gets them there.
  function adminRoomMenu(it) {
    const id = it.room_id;
    const replace = { label: "Replace room", confirm: REPLACE_ROOM, run: (btn) => roomAction("/widget/api/replace_room", id, null, btn) };
    let items = [];
    if (it.kind === "Profile") {
      items = [replace];
      if (it.owner_matrix_id === ctx.matrix_user_id) {
        items.push({ label: "Unlink profile", danger: true, confirm: unlinkProfile("@" + it.maps_to), run: (btn) => roomAction("/widget/api/unlink_profile", id, null, btn) });
        items.push({ label: "Delete profile", danger: true, confirm: deleteProfile("@" + it.maps_to), run: (btn) => roomAction("/widget/api/delete_profile", id, null, btn) });
      }
    } else if (it.kind === "Remote User") items = backfillItems(id).concat([replace]);
    else if (it.kind === "Notifications") items = [Object.assign({}, replace, { confirm: REPLACE_NOTIFICATIONS })];
    else if (it.kind === "Chat") items = [replace];
    else if (it.kind === "Space" && it.owner_matrix_id) items = [replaceSpace("/widget/api/admin/replace_space", { user: it.owner_matrix_id })];
    return moreMenu([{ label: "Invite me", run: (btn) => {
      btn.disabled = true;
      api("/widget/api/admin/room_invite", { method: "POST", body: { room: id } })
        .then(() => toast("Invited, check your invites.", true))
        .catch((e) => toast(e.message, false))
        .finally(() => { btn.disabled = false; });
    } }].concat(items), "Room actions");
  }

  function renderAdminRoomsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by room id, maps to, owner…" });
    const kindSelect = dropdown([{ value: "all", label: "All kinds" }], "all", () => renderList(), "Kind");
    const countLine = el("div", { class: "sub", text: "" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const kind = kindSelect.value;
      const filtered = allItems.filter((it) => {
        if (kind !== "all" && it.kind !== kind) return false;
        if (!q) return true;
        return (it.room_id + " " + it.kind + " " + it.maps_to + " " + (it.owner_matrix_id || "")).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " rooms.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching rooms." }));
        return;
      }
      filtered.forEach((it) => {
        list.appendChild(el("div", { class: "list-item" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [badge(it.kind, true), el("span", { text: it.room_id })]),
            el("div", { class: "note", text: "maps to: " + it.maps_to + " · owner: " + (it.owner_matrix_id || "shared, no single owner") }),
          ]),
          adminRoomMenu(it),
        ]));
      });
    }

    filterInput.addEventListener("input", renderList);

    const backstageBody = el("div", {}, [el("div", { class: "muted", text: "Loading…" })]);
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Backstage space" }),
      el("div", { class: "sub", text: "A single shared space every ghost joins once, so Remote User Rooms and Profile Rooms can let them join without an invite every time. Never used for chat or notifications rooms." }),
      backstageBody,
    ]));

    api("/widget/api/admin/backstage_space").then((data) => {
      backstageBody.innerHTML = "";
      if (!data.enabled) {
        backstageBody.appendChild(el("div", { class: "muted", text: "Disabled (bridge.backstage_space_enabled is off)." + (data.room_id ? " Room ID from before it was disabled: " + data.room_id : "") }));
        return;
      }
      backstageBody.appendChild(el("div", { class: "row" }, [
        el("span", { class: "mono grow", text: data.room_id || "(not created yet)" }),
        plainButton("Receive Invite",
          withConfirm("Receive an invite to the backstage space?", (btn) => {
            return api("/widget/api/admin/backstage_space/invite", { method: "POST", body: {} })
              .then(() => toast("Invited, check your invites.", true))
              .catch((err) => toast(err.message, false))
              .finally(() => { btn.disabled = false; });
          })),
      ]));
    }).catch(() => { backstageBody.innerHTML = ""; backstageBody.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Mapped rooms" }),
      el("div", { class: "sub", text: "Every Matrix room this bridge manages, and what it stands for on Bluesky." }),
      el("div", { class: "row" }, [filterInput, kindSelect]),
      countLine,
      list,
    ]));

    api("/widget/api/admin/rooms").then((data) => {
      allItems = data.rooms;
      const kinds = Array.from(new Set(allItems.map((it) => it.kind))).sort();
      kindSelect.setOptions([{ value: "all", label: "All kinds" }].concat(kinds));
      renderList();
    }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
  }

  function renderAdminSettingsSubTab(app) {
    let allItems = [];
    const filterInput = el("input", { type: "search", placeholder: "Filter by key, label, description…" });
    const sectionSelect = dropdown([{ value: "all", label: "All sections" }], "all", () => renderList(), "Section");
    const countLine = el("div", { class: "sub", text: "" });
    const banner = el("div", { class: "source-notice hidden" });
    const list = el("div", { class: "list divided" }, [el("div", { class: "muted", text: "Loading…" })]);

    function valueControl(item) {
      if (item.sensitive) {
        return el("div", { class: "row note" }, [icon("lock"), el("span", { text: "Set in config.yaml, not shown here." })]);
      }
      if (item.type === "bool") return toggleRow("", "", item.value, null, !item.editable);
      if (item.type === "enum") {
        const choice = dropdown(item.enum_choices || [], item.value, null, item.label);
        choice.disabled = !item.editable;
        return choice;
      }
      if (item.type === "list_str") {
        return el("textarea", { rows: "3", disabled: item.editable ? null : "disabled", text: (item.value || []).join("\n") });
      }
      const inputType = (item.type === "int" || item.type === "float") ? "number" : "text";
      return el("input", Object.assign(
        { type: inputType, value: item.value === null || item.value === undefined ? "" : String(item.value) },
        item.type === "float" ? { step: "any" } : {},
        item.editable ? {} : { disabled: "disabled" },
      ));
    }

    function coerceValue(item, control) {
      if (item.type === "bool") return control.input.checked;
      if (item.type === "int") {
        const n = parseInt(control.value, 10);
        if (Number.isNaN(n)) throw new Error("Enter a whole number.");
        return n;
      }
      if (item.type === "float") {
        const n = parseFloat(control.value);
        if (Number.isNaN(n)) throw new Error("Enter a number.");
        return n;
      }
      if (item.type === "list_str") {
        return control.value.split("\n").map((s) => s.trim()).filter((s) => s.length);
      }
      return control.value;
    }

    function renderList() {
      const q = filterInput.value.trim().toLowerCase();
      const section = sectionSelect.value;
      const filtered = allItems.filter((it) => {
        if (section !== "all" && it.section !== section) return false;
        if (!q) return true;
        return (it.key + " " + it.label + " " + it.description).toLowerCase().indexOf(q) !== -1;
      });
      list.innerHTML = "";
      countLine.textContent = filtered.length + " of " + allItems.length + " settings.";
      if (!filtered.length) {
        list.appendChild(el("div", { class: "muted", text: "No matching settings." }));
        return;
      }
      filtered.forEach((it) => {
        const control = valueControl(it);
        const badges = [badge(it.section, true), badge(
          it.sensitive ? "secret" : !it.editable ? "config.yaml only" : it.source === "database" ? "database override" : "config.yaml")];

        const actions = [];
        if (it.editable) {
          actions.push(small(primaryButton("Save", (e) => {
            let value;
            try { value = coerceValue(it, control); } catch (err) { toast(err.message, false); return; }
            doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key), { value: value }, e.currentTarget).then(loadSettings);
          })));
          if (it.source === "database") {
            actions.push(small(plainButton("Reset to config.yaml value", (e) =>
              doAction("/widget/api/admin/settings/" + encodeURIComponent(it.key) + "/reset", {}, e.currentTarget).then(loadSettings))));
          }
        }

        list.appendChild(el("div", { class: "list-item stack" }, [
          el("div", { class: "meta" }, [
            el("div", { class: "name wrap" }, [el("span", { text: it.label })].concat(badges)),
            el("div", { class: "mono muted", text: it.key }),
            el("div", { class: "note", text: it.description }),
            el("div", { class: "value" }, [control]),
          ]),
          el("div", { class: "actions" }, actions),
        ]));
      });
    }

    function loadSettings() {
      api("/widget/api/admin/settings").then((data) => {
        allItems = data.settings;
        banner.classList.toggle("hidden", !!data.overrides_enabled);
        banner.textContent = data.overrides_enabled ? "" :
          "Database setting overrides are disabled for this deployment (bridge.allow_db_setting_overrides: false). Every setting below is config.yaml only.";
        const sections = Array.from(new Set(allItems.map((it) => it.section))).sort();
        sectionSelect.setOptions([{ value: "all", label: "All sections" }].concat(sections));
        renderList();
      }).catch(() => { list.innerHTML = ""; list.appendChild(el("div", { class: "muted", text: "Couldn't load." })); });
    }

    filterInput.addEventListener("input", renderList);

    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Settings" }),
      el("div", { class: "sub", text: "Every bridge setting, documented here whether or not it can be changed from this page." }),
      banner,
      el("div", { class: "row" }, [filterInput, sectionSelect]),
      countLine,
      list,
    ]));

    loadSettings();
  }

  async function loadContext() {
    const first = !ctx;
    ctx = bridge.absent ? localContext() : await api("/widget/api/context");
    contextKnown();
    rememberHints();
    loadIdentityState();
    // Home is drawn already: leave its feed and search box alone.
    if (first && homeState && currentTab === "home" && !profileView && !threadView && !createIdentityView) { renderSidebar(); refreshHomeMenu(); }
    else render();
  }

  // -- the client's Back (shared: ui.js steps) ------------------------------------

  function stepNow() {
    return {
      tab: currentTab,
      sub: currentTab === "settings" ? settingsSubTab : currentTab === "admin" ? adminSubTab : undefined,
      feed: currentTab === "home" && homeState ? homeState.feed : null,
      view: createIdentityView ? { name: "new-identity", data: createIdentityView } : profileView ? { name: "account", data: profileView } : threadView ? { name: "thread", data: threadView } : null,
    };
  }
  function showStep(step) {
    const open = (name) => (step.view && step.view.name === name ? step.view.data : null);
    currentTab = step.tab;
    if (step.tab === "settings") settingsSubTab = step.sub || "general";
    if (step.tab === "admin") adminSubTab = step.sub || "access";
    createIdentityView = open("new-identity");
    profileView = open("account");
    threadView = open("thread");
    mobileMenuOpen = false;
    if (step.tab === "home" && step.live) homeState = step.live;
    else if (step.tab === "home" && step.feed && !(homeState && homeState.feed === step.feed)) homeState = newHomeState(step.feed);
    if (step.tab === "home" && step.feed) saveFeedChoice(step.feed);
    render();
  }

  let startGeneration = 0;
  let connectError = "";
  let connecting = null;

  function failConnecting(message) {
    startGeneration++;
    connectError = message;
    if (signIn) signIn.fail(new Error(message));
    render();
  }

  function renderConnectError(app) {
    app.appendChild(el("div", { class: "section" }, [
      el("h2", { text: "Couldn't connect" }),
      el("div", { class: "sub", text: connectError }),
      el("div", { class: "row" }, [primaryButton("Retry", () => start()), connectOptions()]),
    ]));
  }

  // "Connecting…", in place of whatever needs the sign-in.
  function connectingNode() {
    if (!connecting) {
      const cancelBtn = plainButton("Cancel", () => failConnecting("Cancelled."));
      cancelBtn.classList.add("hidden");
      connecting = el("div", { class: "spinner" }, [el("div", { text: "Connecting…" }), cancelBtn]);
      setTimeout(() => { cancelBtn.classList.remove("hidden"); }, 3000);
    }
    return connecting;
  }

  async function start() {
    const myGeneration = ++startGeneration;
    sessionId = null;
    homeState = null;
    steps.forgetFeeds();
    connecting = null;
    connectError = "";
    signIn = {};
    signIn.done = new Promise((resolve, reject) => { signIn.ok = resolve; signIn.fail = reject; });
    signIn.done.catch(() => {});
    render();
    try {
      bridge.restart = start; // the Sign In button starts again
      await findBridge(params);
      if (myGeneration !== startGeneration) return;
      if (!bridge.absent) {
        const creds = await getOpenIdToken();
        if (myGeneration !== startGeneration) return; // cancelled, or superseded by a newer attempt
        let session = null, refused = null;
        try {
          session = await api("/widget/api/session", {
            method: "POST",
            body: { access_token: creds.access_token, matrix_server_name: creds.matrix_server_name },
          });
        } catch (e) { refused = e; }
        if (myGeneration !== startGeneration) return;
        // Not one of this bridge's users: their own homeserver's bridge,
        // if it has one, so its posts and rooms are theirs.
        if (refused || session.outsider) {
          const home = await signInAtHome(creds);
          if (myGeneration !== startGeneration) return;
          if (home) { session = home; refused = null; }
        }
        if (refused) throw refused;
        if (!tooOld(session) && acceptSession(session)) { sessionId = session.session_id; outsider = !!session.outsider; }
      }
      if (bridge.absent) outsider = true;
      signIn.ok();
      syncPrefs(bridge.absent ? null : api, feedsSynced);
      if (refreshHome) refreshHome();
      await loadContext();
    } catch (e) {
      if (myGeneration !== startGeneration) return;
      failConnecting(e.message);
    }
  }

  let collapsedBefore = false;
  try { collapsedBefore = localStorage.getItem("bluesky-bridge-sidebar-collapsed") === "1"; } catch (e) {}
  initSidebar("bluesky-bridge-sidebar-width", collapsedBefore);
  initFloatingButtons(() => { mobileMenuOpen = true; render(); });

  steps.begin({ now: stepNow, live: () => (currentTab === "home" ? homeState : null), show: showStep });
  start();
})();
</script>
</body>
</html>
""").replace("/*DIRECT_JS*/", _DIRECT_FILE.read_text(encoding="utf-8")).replace("/*HLS_VERSION*/", HLS_VERSION),
            nav=[("public", "Home"), ("user-profile-solid", "Profile"), ("settings", "Settings")])
