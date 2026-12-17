  // -- reading Bluesky from the page itself ------------------------------------------
  //
  // Feeds, threads, profiles and account search, asked of Bluesky's public
  // API straight from here instead of by the bridge, as the same objects
  // bridge.widget_browse answers with (normalize_post and the rest there are
  // the originals: keep the two alike). Posts are plain text with links
  // marked by position, so nothing a stranger wrote is ever used as HTML.

  const APPVIEW = "https://public.api.bsky.app";
  const DIRECT_PAGE = 30;
  const DISCOVER = "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot";
  const DID_RE = /^did:(plc:[a-z2-7]{24}|web:[A-Za-z0-9.%-]+)$/;
  const HANDLE_RE = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

  async function appview(method, params) {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), 15000);
    try {
      const res = await fetch(APPVIEW + "/xrpc/" + method + "?" + new URLSearchParams(params), {
        signal: abort.signal, credentials: "omit", referrerPolicy: "no-referrer",
      });
      if (!res.ok) throw new Error("Bluesky answered " + res.status + ".");
      return await res.json();
    } finally { clearTimeout(timer); }
  }

  function isObject(v) { return !!v && typeof v === "object" && !Array.isArray(v); }
  function obj(v) { return isObject(v) ? v : {}; }
  function list(v) { return Array.isArray(v) ? v : []; }
  function str(v) { return v === undefined || v === null || v === false ? "" : String(v); }
  function num(v) { return Number.isInteger(v) ? v : 0; }
  function escapeHtml(text) {
    return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#x27;");
  }
  function pathPart(text) { return encodeURIComponent(text).replace(/%3A/g, ":"); }
  function postUrl(did, rkey) { return "https://bsky.app/profile/" + pathPart(did) + "/post/" + encodeURIComponent(rkey); }
  function rkeyOf(uri) { return uri.slice(uri.lastIndexOf("/") + 1); }

  // Facets mark the text by UTF-8 byte positions. Malformed or overlapping
  // ones are left out.
  function renderText(text, facets) {
    const raw = new TextEncoder().encode(text);
    const decode = (from, to) => escapeHtml(new TextDecoder("utf-8", { ignoreBOM: true }).decode(raw.subarray(from, to)));
    const spans = [];
    list(facets).forEach((facet) => {
      const index = obj(obj(facet).index), feature = obj(list(obj(facet).features)[0]);
      const start = index.byteStart, end = index.byteEnd, kind = str(feature.$type);
      let href = "";
      if (kind.endsWith("#link") && feature.uri) href = str(feature.uri);
      else if (kind.endsWith("#mention") && feature.did) href = "https://bsky.app/profile/" + feature.did;
      else if (kind.endsWith("#tag") && feature.tag) href = "https://bsky.app/hashtag/" + feature.tag;
      if (Number.isInteger(start) && Number.isInteger(end) && start >= 0 && start < end && end <= raw.length && href.startsWith("https://")) {
        spans.push([start, end, href]);
      }
    });
    spans.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    let out = "", at = 0;
    spans.forEach(([start, end, href]) => {
      if (start < at) return;
      out += decode(at, start) + '<a href="' + escapeHtml(href) + '">' + decode(start, end) + "</a>";
      at = end;
    });
    return (out + decode(at, raw.length)).replace(/\n/g, "<br>");
  }

  // A profile's description, with its links made clickable.
  function bioHtml(text) {
    return text.split(/(https?:\/\/[^\s<>"]+)/).map((part) => /^https?:\/\//.test(part)
      ? '<a href="' + escapeHtml(part) + '" target="_blank" rel="noopener">' + escapeHtml(part) + "</a>"
      : escapeHtml(part)).join("").replace(/\n/g, "<br>");
  }

  function authorOf(view) {
    view = obj(view);
    const handle = str(view.handle);
    return {
      did: str(view.did), handle: handle, display_name: str(view.displayName) || handle,
      avatar_url: typeof view.avatar === "string" ? view.avatar : null,
    };
  }

  // {media, external, quoted} of a post's embed view.
  function embedOf(embed, url) {
    const out = { media: [], external: null, quoted: null };
    if (!isObject(embed)) return out;
    const kind = str(embed.$type);
    if (kind.startsWith("app.bsky.embed.recordWithMedia")) {
      const inner = embedOf(embed.media, url);
      out.media = inner.media;
      out.external = inner.external;
      out.quoted = isObject(embed.record) ? embed.record.record : null;
    } else if (kind.startsWith("app.bsky.embed.images")) {
      list(embed.images).forEach((image) => {
        if (isObject(image) && typeof image.thumb === "string") {
          out.media.push({ type: "image", url: image.thumb, full_url: image.fullsize || image.thumb, description: str(image.alt) });
        }
      });
    } else if (kind.startsWith("app.bsky.embed.video")) {
      if (typeof embed.playlist === "string" && embed.playlist.startsWith("https://")) {
        const ratio = obj(embed.aspectRatio);
        const sized = [ratio.width, ratio.height].every((n) => Number.isInteger(n) && n > 0);
        out.media.push({
          type: "video", url: embed.playlist, full_url: url, description: str(embed.alt) || "Video",
          poster: typeof embed.thumbnail === "string" ? embed.thumbnail : null,
          aspect: sized ? ratio.width + " / " + ratio.height : null,
        });
      }
    } else if (kind.startsWith("app.bsky.embed.external")) {
      const card = embed.external;
      if (isObject(card) && typeof card.uri === "string" && /^https?:\/\//.test(card.uri)) {
        out.external = {
          uri: card.uri, title: str(card.title), description: str(card.description),
          thumb: typeof card.thumb === "string" ? card.thumb : null,
        };
      }
    } else if (kind.startsWith("app.bsky.embed.record")) {
      out.quoted = embed.record;
    }
    return out;
  }

  function quoteOf(view) {
    if (!isObject(view) || !str(view.$type).endsWith("#viewRecord")) return null;
    const uri = str(view.uri);
    if (!uri.includes("/app.bsky.feed.post/")) return null;
    const value = obj(view.value), author = authorOf(view.author);
    return {
      uri: uri, url: postUrl(author.did || uri.split("/")[2], rkeyOf(uri)), author: author,
      content_html: renderText(str(value.text), value.facets), created_at: value.createdAt || view.indexedAt || null,
    };
  }

  function directPost(view, reason, reply) {
    if (!isObject(view) || typeof view.uri !== "string") return null;
    const record = obj(view.record), author = authorOf(view.author);
    const url = postUrl(author.did || str(view.uri.split("/")[2]), rkeyOf(view.uri));
    const embed = embedOf(view.embed, url);
    const post = {
      uri: view.uri, cid: str(view.cid), url: url, author: author,
      created_at: record.createdAt || view.indexedAt || null,
      content_html: renderText(str(record.text), record.facets),
      media: embed.media, external: embed.external, quote: quoteOf(embed.quoted),
      counts: { replies: num(view.replyCount), reposts: num(view.repostCount) + num(view.quoteCount), likes: num(view.likeCount) },
      in_reply_to: null, reply_hint_handle: null, reply_hint_display_name: null, reposted_by: null,
      already_imported: false, matrix_room_id: null, matrix_event_id: null,
    };
    const parent = obj(record.reply).parent;
    if (isObject(parent) && typeof parent.uri === "string") {
      post.in_reply_to = parent.uri;
      if (isObject(reply) && isObject(reply.parent)) {
        const hint = authorOf(reply.parent.author);
        post.reply_hint_handle = hint.handle || null;
        post.reply_hint_display_name = hint.display_name || null;
      }
    }
    if (isObject(reason) && str(reason.$type).endsWith("#reasonRepost")) post.reposted_by = authorOf(reason.by);
    return post;
  }
  function directPosts(items) {
    return list(items).filter(isObject).map((item) => directPost(item.post, item.reason, item.reply)).filter(Boolean);
  }

  function generatorOf(view) {
    if (!isObject(view) || typeof view.uri !== "string") return null;
    return {
      uri: view.uri, display_name: str(view.displayName) || rkeyOf(view.uri), description: str(view.description),
      avatar_url: typeof view.avatar === "string" ? view.avatar : null, creator_handle: authorOf(view.creator).handle,
    };
  }

  // The at:// address a bsky.app link or at:// address names; throws if it
  // isn't one of that kind.
  async function referenceOf(text, linkPart, collection) {
    const m = text.trim().match(new RegExp("^https?://(?:www\\.)?bsky\\.app/profile/([^/?#]+)/" + linkPart + "/([A-Za-z0-9._:~-]+)/?(?:[?#].*)?$"))
      || text.trim().match(new RegExp("^at://([^/]+)/" + collection.replace(/\./g, "\\.") + "/([A-Za-z0-9._:~-]+)$"));
    if (!m) throw new Error("That isn't a Bluesky link of that kind.");
    let did = decodeURIComponent(m[1]).replace(/^@/, "");
    if (!DID_RE.test(did)) {
      if (!HANDLE_RE.test(did.toLowerCase())) throw new Error("That isn't a Bluesky link of that kind.");
      did = (await appview("com.atproto.identity.resolveHandle", { handle: did.toLowerCase() })).did;
      if (!DID_RE.test(did)) throw new Error("Couldn't find that account.");
    }
    return "at://" + did + "/" + collection + "/" + m[2];
  }

  function threadNode(node) { return isObject(node) && str(node.$type).endsWith("#threadViewPost"); }
  function directThread(thread) {
    const ancestors = [];
    for (let parent = thread.parent; threadNode(parent); parent = parent.parent) {
      const post = directPost(parent.post);
      if (post) ancestors.unshift(post);
    }
    const focus = directPost(thread.post);
    const replies = list(thread.replies).filter(threadNode).map((node) => {
      const reply = directPost(node.post);
      if (!reply) return null;
      const answer = list(node.replies).find((child) =>
        threadNode(child) && obj(obj(child.post).author).did === (focus ? focus.author.did : undefined));
      reply.op_reply = answer ? directPost(answer.post) : null;
      return reply;
    }).filter(Boolean);
    return { ancestors: ancestors, post: focus, replies: replies };
  }

  // Each answers like the bridge's route of that name.
  const direct = {
    async timeline(feed, cursor) {
      const uri = feed === "discover" ? DISCOVER : await referenceOf(feed, "feed", "app.bsky.feed.generator");
      const data = await appview("app.bsky.feed.getFeed", Object.assign({ feed: uri, limit: DIRECT_PAGE }, cursor ? { cursor: cursor } : {}));
      return { posts: directPosts(data.feed), cursor: data.cursor || null, needs_profile: false };
    },
    async thread(reference) {
      const uri = await referenceOf(reference, "post", "app.bsky.feed.post");
      const data = await appview("app.bsky.feed.getPostThread", { uri: uri, depth: 2, parentHeight: 40 });
      if (!threadNode(data.thread)) throw new Error("Couldn't load that post. It may have been deleted, or its author limits who can see it.");
      return directThread(data.thread);
    },
    async profilePosts(actor, cursor) {
      const data = await appview("app.bsky.feed.getAuthorFeed", Object.assign(
        { actor: actor, limit: DIRECT_PAGE, filter: "posts_and_author_threads" }, cursor ? { cursor: cursor } : {}));
      return { posts: directPosts(data.feed), cursor: data.cursor || null };
    },
    async profile(actor) {
      const data = await appview("app.bsky.actor.getProfile", { actor: actor });
      if (!DID_RE.test(data.did)) throw new Error("Couldn't find that account.");
      const author = authorOf(data);
      return Object.assign(author, {
        bio_html: bioHtml(str(data.description)), banner_url: typeof data.banner === "string" ? data.banner : null,
        followers_count: num(data.followersCount), follows_count: num(data.followsCount), posts_count: num(data.postsCount),
        url: "https://bsky.app/profile/" + (author.handle || author.did),
      });
    },
    async accounts(q) {
      const data = await appview("app.bsky.actor.searchActors", { q: q, limit: 8 });
      return list(data.actors).filter(isObject).map(authorOf);
    },
    async suggestedFeeds() {
      const feeds = [];
      for (const method of ["app.bsky.feed.getSuggestedFeeds", "app.bsky.unspecced.getPopularFeedGenerators"]) {
        const data = await appview(method, { limit: 15 }).catch(() => ({}));
        list(data.feeds).forEach((view) => {
          const feed = generatorOf(view);
          if (feed && feed.uri !== DISCOVER && feeds.every((f) => f.uri !== feed.uri)) feeds.push(feed);
        });
      }
      return feeds;
    },
    async feedInfo(reference) {
      const uri = await referenceOf(reference, "feed", "app.bsky.feed.generator");
      const data = await appview("app.bsky.feed.getFeedGenerator", { feed: uri });
      const feed = generatorOf(data.view);
      if (!feed) throw new Error("Couldn't find that feed.");
      return Object.assign(feed, { is_online: data.isOnline !== false });
    },
  };

  // The user's own Bluesky account, signed in from this page.
  //
  // Its tokens are kept in this browser only: the bridge never sees them.
  // Signing in is atproto OAuth (tokens bound to a DPoP key this browser
  // keeps and that not even this page can read out), or an app password.

  const LOGINS_KEY = "bluesky-bridge-sign-ins";
  const OAUTH_SCOPE = "atproto transition:generic";
  // A Bluesky post's length, in what reads as characters, and the largest
  // picture it takes.
  const POST_GRAPHEMES = 300;
  const IMAGE_BYTES = 1000000;
  // Bluesky's video service: it takes an MP4 of up to 300 MB, makes it
  // playable and puts it on the account's PDS with a token the account
  // gives it (valid for 30 minutes, as Bluesky's own app asks for). Its
  // progress is asked for every 1.5 seconds, for 10 minutes at most.
  const VIDEO_SERVICE = "https://video.bsky.app";
  const VIDEO_SERVICE_DID = "did:web:video.bsky.app";
  const VIDEO_BYTES = 300000000;
  const VIDEO_TOKEN_SECONDS = 30 * 60;
  const VIDEO_POLL_MS = 1500;
  const VIDEO_WAIT_MS = 10 * 60 * 1000;
  // Why Bluesky couldn't make a video playable, by its own codes.
  const VIDEO_FAILURES = {
    video_too_long: "That video is too long for Bluesky.",
    bad_aspect_ratio: "Bluesky doesn't take videos of that shape.",
    unsupported_codec: "Bluesky can't play that video's format.",
    encoded_video_too_large: "That video is too big for Bluesky once processed. Try a smaller one.",
    encoding_failure: "Bluesky couldn't process that video.",
    pds_upload_failure: "Bluesky couldn't put the video on your account's server. Try again.",
    pds_upload_unsupported_blob_size: "Your account's server doesn't take videos this big. Try a smaller one.",
  };
  // Whether Bluesky takes this file as a video; throws why not.
  function videoFits(file) {
    if (file.type !== "video/mp4") throw new Error("Bluesky takes videos as MP4 only. Convert it to MP4 first, or send it through the bridge.");
    if (file.size > VIDEO_BYTES) throw new Error("That video is too big for Bluesky: " + (VIDEO_BYTES / 1000000) + " MB at most.");
  }

  // What the user's server said, in its words.
  class AccountRefused extends Error {
    constructor(message, status, code) { super(message); this.status = status; this.code = code; }
  }

  function hostName(url) { try { return new URL(url).host; } catch (e) { return String(url); } }
  // An https address's origin, or "" for anything else.
  function httpsOrigin(text) {
    try {
      const u = new URL(text);
      return u.protocol === "https:" && !u.username && !u.password ? u.origin : "";
    } catch (e) { return ""; }
  }
  async function askUrl(url, opts) {
    opts = opts || {};
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), opts.timeout || 15000);
    try {
      return await fetch(url, {
        method: opts.method || "GET", headers: opts.headers || {}, body: opts.body,
        signal: abort.signal, credentials: "omit", referrerPolicy: "no-referrer",
      });
    } catch (e) {
      throw new Error("Couldn't reach " + hostName(url) + ".");
    } finally { clearTimeout(timer); }
  }
  async function getJson(url, headers) {
    const res = await askUrl(url, { headers: headers });
    if (!res.ok) throw new Error(hostName(url) + " answered " + res.status + ".");
    try { return obj(await res.json()); } catch (e) { throw new Error(hostName(url) + " answered something else."); }
  }
  async function answerOf(res, where) {
    let data = {};
    try { data = obj(await res.json()); } catch (e) {}
    if (!res.ok) {
      const said = str(data.message) || str(data.error_description) || str(data.error);
      throw new AccountRefused(hostName(where) + (said ? ": " + said : " answered " + res.status + "."), res.status, str(data.error));
    }
    return data;
  }

  // Who an account is, and where it lives.

  // A handle's DID, from its DNS record or its own site, else as Bluesky's
  // AppView has it.
  async function didOfHandle(handle) {
    const fromDns = async () => {
      const data = await getJson("https://cloudflare-dns.com/dns-query?" + new URLSearchParams({ name: "_atproto." + handle, type: "TXT" }), { Accept: "application/dns-json" });
      const dids = list(data.Answer).map((a) => str(obj(a).data).replace(/"/g, "")).filter((t) => t.startsWith("did=")).map((t) => t.slice(4));
      if (dids.length !== 1 || !DID_RE.test(dids[0])) throw new Error("No DNS record.");
      return dids[0];
    };
    const fromSite = async () => {
      const res = await askUrl("https://" + handle + "/.well-known/atproto-did");
      const did = res.ok ? (await res.text()).trim() : "";
      if (!DID_RE.test(did)) throw new Error("No well-known.");
      return did;
    };
    try { return await Promise.any([fromDns(), fromSite()]); } catch (e) { /* the AppView, then */ }
    try {
      const did = str((await appview("com.atproto.identity.resolveHandle", { handle: handle })).did);
      if (DID_RE.test(did)) return did;
    } catch (e) {}
    throw new Error("Couldn't find the account " + handle + ".");
  }
  async function didDocument(did) {
    const url = did.startsWith("did:plc:") ? "https://plc.directory/" + did
      : "https://" + decodeURIComponent(did.slice("did:web:".length)) + "/.well-known/did.json";
    const doc = await getJson(url);
    if (doc.id !== did) throw new Error("Couldn't find that account.");
    return doc;
  }
  function pdsOf(doc) {
    const service = list(doc.service).find((s) => isObject(s) && (s.id === "#atproto_pds" || s.id === doc.id + "#atproto_pds")
      && s.type === "AtprotoPersonalDataServer" && typeof s.serviceEndpoint === "string");
    return service ? httpsOrigin(service.serviceEndpoint) : "";
  }
  function handleOf(doc) {
    const aka = list(doc.alsoKnownAs).find((a) => typeof a === "string" && a.startsWith("at://"));
    return aka ? aka.slice(5).toLowerCase() : "";
  }
  // {did, handle, pds} of a handle (or DID) as the user typed it. The
  // handle has to name the account and the account the handle.
  async function accountOf(text) {
    const name = text.trim().replace(/^@/, "");
    const typedDid = DID_RE.test(name);
    if (!typedDid && !HANDLE_RE.test(name.toLowerCase())) throw new Error("That isn't a Bluesky handle, like alice.bsky.social.");
    const did = typedDid ? name : await didOfHandle(name.toLowerCase());
    const doc = await didDocument(did);
    const pds = pdsOf(doc), handle = handleOf(doc);
    if (!pds) throw new Error("Couldn't find the server that account is on.");
    if (!typedDid && handle !== name.toLowerCase()) throw new Error("That handle doesn't check out: its account names another.");
    return { did: did, handle: handle || did, pds: pds };
  }

  // DPoP: a key of this browser's, which signs every request.

  function b64url(bytes) {
    let s = "";
    new Uint8Array(bytes).forEach((b) => { s += String.fromCharCode(b); });
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function b64urlText(text) { return b64url(new TextEncoder().encode(text)); }
  function sha256(text) { return crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)); }

  // Keys are kept in IndexedDB, which can keep them unreadable. Where the
  // browser keeps nothing, they last as long as the page. An app the page
  // runs inside of keeps them itself (page/loader.js).
  const heldKeys = {};
  const keyStore = window.__widgetKeys ? {
    get(id) { return window.__widgetKeys.get(id); },
    put(id, keys) { return window.__widgetKeys.put(id, keys); },
    drop(id) { delete heldKeys[id]; return window.__widgetKeys.drop(id); },
  } : {
    db: null,
    open() {
      if (!this.db) {
        this.db = new Promise((resolve, reject) => {
          const req = indexedDB.open("bluesky-bridge-keys", 1);
          req.onupgradeneeded = () => req.result.createObjectStore("dpop");
          req.onsuccess = () => resolve(req.result);
          req.onerror = () => reject(req.error);
        });
        this.db.catch(() => { this.db = null; });
      }
      return this.db;
    },
    async run(mode, work) {
      const db = await this.open();
      return new Promise((resolve, reject) => {
        const tx = db.transaction("dpop", mode);
        const req = work(tx.objectStore("dpop"));
        tx.oncomplete = () => resolve(req.result);
        tx.onerror = tx.onabort = () => reject(tx.error);
      });
    },
    get(id) { return this.run("readonly", (s) => s.get(id)).catch(() => undefined); },
    put(id, keys) { return this.run("readwrite", (s) => s.put(keys, id)).catch(() => {}); },
    drop(id) { delete heldKeys[id]; return this.run("readwrite", (s) => s.delete(id)).catch(() => {}); },
  };
  async function newDpopKey(id) {
    const keys = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, false, ["sign", "verify"]);
    heldKeys[id] = keys;
    await keyStore.put(id, keys);
    return keys;
  }
  async function dpopKey(id) {
    if (heldKeys[id]) return heldKeys[id];
    const keys = await keyStore.get(id);
    if (keys && keys.privateKey) heldKeys[id] = keys;
    return heldKeys[id] || null;
  }
  // A DPoP proof (RFC 9449) for one request: ath ties it to the access
  // token, nonce is the server's latest.
  async function dpopProof(keys, method, url, nonce, accessToken) {
    const pub = await crypto.subtle.exportKey("jwk", keys.publicKey);
    const header = { typ: "dpop+jwt", alg: "ES256", jwk: { kty: pub.kty, crv: pub.crv, x: pub.x, y: pub.y } };
    const u = new URL(url);
    const claims = { jti: crypto.randomUUID(), htm: method, htu: u.origin + u.pathname, iat: Math.floor(Date.now() / 1000) };
    if (nonce) claims.nonce = nonce;
    if (accessToken) claims.ath = b64url(await sha256(accessToken));
    const signing = b64urlText(JSON.stringify(header)) + "." + b64urlText(JSON.stringify(claims));
    const signature = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, keys.privateKey, new TextEncoder().encode(signing));
    return signing + "." + b64url(signature);
  }
  // Each server's latest nonce, by origin.
  const dpopNonces = {};
  async function wantsNonce(res) {
    if (res.status !== 400 && res.status !== 401) return false;
    if (/use_dpop_nonce/.test(res.headers.get("WWW-Authenticate") || "")) return true;
    try { return obj(await res.clone().json()).error === "use_dpop_nonce"; } catch (e) { return false; }
  }
  // A request with a proof, made again with the server's nonce when it asks
  // for one (each server does at first, and now and then after).
  async function withDpop(keys, url, opts, accessToken) {
    const origin = new URL(url).origin;
    for (let tries = 0; ; tries++) {
      const used = dpopNonces[origin];
      const headers = Object.assign({}, opts.headers, { DPoP: await dpopProof(keys, opts.method || "GET", url, used, accessToken) });
      const res = await askUrl(url, Object.assign({}, opts, { headers: headers }));
      const nonce = res.headers.get("DPoP-Nonce");
      if (nonce) dpopNonces[origin] = nonce;
      if (tries < 2 && nonce && nonce !== used && await wantsNonce(res)) continue;
      return res;
    }
  }
  // A form POST to the user's authorization server.
  async function oauthPost(keys, url, form) {
    const res = await withDpop(keys, url, {
      method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(form).toString(),
    });
    return answerOf(res, url);
  }
  // The authorization server of the user's PDS, and its endpoints.
  async function authServerOf(pds) {
    const resource = await getJson(pds + "/.well-known/oauth-protected-resource");
    const issuer = httpsOrigin(str(list(resource.authorization_servers)[0]));
    if (!issuer) throw new Error(hostName(pds) + " doesn't offer this sign-in.");
    const meta = await getJson(issuer + "/.well-known/oauth-authorization-server");
    const endpoints = ["pushed_authorization_request_endpoint", "authorization_endpoint", "token_endpoint"];
    if (meta.issuer !== issuer || !endpoints.every((k) => typeof meta[k] === "string" && httpsOrigin(meta[k]))) {
      throw new Error(hostName(issuer) + " doesn't offer this sign-in.");
    }
    return meta;
  }

  // The accounts signed in here.

  const heldLogins = {}; // when the browser keeps nothing
  const blueskyLogins = {
    all() { return Object.assign({}, recall(LOGINS_KEY), heldLogins); },
    get(did) {
      const l = this.all()[did];
      return isObject(l) && typeof l.access === "string" && typeof l.pds === "string" ? l : null;
    },
    // The accounts that may post (all of them): [{did, handle, pds, ...}].
    posting() { return Object.keys(this.all()).map((did) => this.get(did)).filter(Boolean); },
    keep(login) {
      heldLogins[login.did] = login;
      const kept = recall(LOGINS_KEY);
      kept[login.did] = login;
      remember(LOGINS_KEY, kept);
    },
    drop(did) {
      delete heldLogins[did];
      const kept = recall(LOGINS_KEY);
      delete kept[did];
      remember(LOGINS_KEY, kept);
    },
    async withPassword(handle, password) {
      const who = await accountOf(handle);
      const res = await askUrl(who.pds + "/xrpc/com.atproto.server.createSession", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ identifier: DID_RE.test(who.handle) ? who.did : who.handle, password: password }),
      });
      let data;
      try { data = await answerOf(res, who.pds); } catch (e) {
        if (e.code === "AuthFactorTokenRequired") throw new Error("This account asks for a code from email at sign-in: use an app password instead.");
        throw e;
      }
      if (data.did !== who.did || typeof data.accessJwt !== "string" || typeof data.refreshJwt !== "string") {
        throw new Error(hostName(who.pds) + " didn't sign you in.");
      }
      this.keep({ did: who.did, handle: str(data.handle) || who.handle, pds: who.pds, kind: "password", access: data.accessJwt, refresh: data.refreshJwt });
      return this.get(who.did);
    },
    // atproto OAuth as a public client (clientId: the bridge's client
    // metadata), with PAR, PKCE and DPoP. The user's server sends the code
    // to the bridge (redirectUri), from which codeFor(state) fetches it;
    // newState(): a one-time state from the bridge. open(url): shows the
    // server's sign-in page.
    async withOAuth(handle, clientId, redirectUri, newState, codeFor, open) {
      const who = await accountOf(handle);
      const server = await authServerOf(who.pds);
      const keyId = "dpop-" + crypto.randomUUID();
      const keys = await newDpopKey(keyId);
      try {
        const verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
        const state = await newState();
        const pushed = await oauthPost(keys, server.pushed_authorization_request_endpoint, {
          client_id: clientId, response_type: "code", response_mode: "query", redirect_uri: redirectUri, scope: OAUTH_SCOPE, state: state,
          code_challenge: b64url(await sha256(verifier)), code_challenge_method: "S256", login_hint: DID_RE.test(who.handle) ? who.did : who.handle,
        });
        if (typeof pushed.request_uri !== "string") throw new Error(hostName(server.issuer) + " didn't start the sign-in.");
        open(server.authorization_endpoint + "?" + new URLSearchParams({ client_id: clientId, request_uri: pushed.request_uri }));
        let answer = null;
        for (let i = 0; i < 90 && !(answer && (answer.code || answer.error)); i++) {
          await new Promise((r) => setTimeout(r, 2000));
          answer = await codeFor(state);
        }
        if (!answer || !answer.code) throw new Error(answer && answer.error ? "Sign-in failed or was cancelled." : "Sign-in wasn't finished.");
        if (answer.iss && answer.iss !== server.issuer) throw new Error("Sign-in came back from another server.");
        const tokens = await oauthPost(keys, server.token_endpoint, {
          grant_type: "authorization_code", code: answer.code, redirect_uri: redirectUri, code_verifier: verifier, client_id: clientId,
        });
        // The tokens have to be for the account asked about, by its own server.
        if (tokens.sub !== who.did || typeof tokens.access_token !== "string" || !/\batproto\b/.test(str(tokens.scope))) {
          throw new Error(hostName(server.issuer) + " didn't sign you in as " + who.handle + ".");
        }
        this.keep({
          did: who.did, handle: who.handle, pds: who.pds, kind: "oauth", access: tokens.access_token, refresh: str(tokens.refresh_token),
          key: keyId, client_id: clientId, issuer: server.issuer, token_endpoint: server.token_endpoint,
          revocation_endpoint: httpsOrigin(str(server.revocation_endpoint)) ? server.revocation_endpoint : "",
        });
        return this.get(who.did);
      } catch (e) {
        keyStore.drop(keyId);
        throw e;
      }
    },
    // New tokens, one renewal at a time per account: a refresh token is
    // good for one use only.
    renewing: {},
    renew(did) {
      if (!this.renewing[did]) this.renewing[did] = this.renewNow(did).finally(() => { delete this.renewing[did]; });
      return this.renewing[did];
    },
    async renewNow(did) {
      const login = this.get(did);
      if (!login || !login.refresh) throw new Error("Sign in to your Bluesky account again.");
      try {
        if (login.kind === "oauth") {
          const keys = await dpopKey(login.key);
          if (!keys) throw new AccountRefused("No key.", 401);
          const tokens = await oauthPost(keys, login.token_endpoint, { grant_type: "refresh_token", refresh_token: login.refresh, client_id: login.client_id });
          if (tokens.sub !== did || typeof tokens.access_token !== "string") throw new AccountRefused("Wrong account.", 401);
          this.keep(Object.assign({}, login, { access: tokens.access_token, refresh: str(tokens.refresh_token) || login.refresh }));
        } else {
          const res = await askUrl(login.pds + "/xrpc/com.atproto.server.refreshSession", { method: "POST", headers: { Authorization: "Bearer " + login.refresh } });
          const data = await answerOf(res, login.pds);
          if (data.did !== did || typeof data.accessJwt !== "string") throw new AccountRefused("Wrong account.", 401);
          this.keep(Object.assign({}, login, { access: data.accessJwt, refresh: str(data.refreshJwt) || login.refresh, handle: str(data.handle) || login.handle }));
        }
      } catch (e) {
        // A sign-in its server no longer takes is gone; one it couldn't be
        // asked about stays.
        if (e instanceof AccountRefused && (e.status === 400 || e.status === 401)) {
          this.drop(did);
          if (login.key) keyStore.drop(login.key);
          throw new Error("Your sign-in to @" + login.handle + " has ended. Sign in to it again.");
        }
        throw e;
      }
    },
    async signOut(did) {
      const login = this.get(did);
      this.drop(did);
      if (!login) return;
      if (login.kind === "oauth") {
        const keys = await dpopKey(login.key);
        if (keys && login.revocation_endpoint && login.refresh) {
          await oauthPost(keys, login.revocation_endpoint, { token: login.refresh, client_id: login.client_id }).catch(() => {});
        }
        keyStore.drop(login.key);
      } else {
        await askUrl(login.pds + "/xrpc/com.atproto.server.deleteSession", { method: "POST", headers: { Authorization: "Bearer " + login.refresh } }).catch(() => {});
      }
    },
  };

  // What the user writes, as Bluesky takes it.

  // Links, mentions and hashtags in text, marked as Bluesky marks them: by
  // UTF-8 byte positions. A mention carries its handle, for its DID to be
  // looked up; the rest carry their facet features.
  function textFacets(text) {
    const encoder = new TextEncoder();
    const bytes = (i) => encoder.encode(text.slice(0, i)).length;
    const found = [];
    const add = (start, end, extra) => found.push(Object.assign({ index: { byteStart: bytes(start), byteEnd: bytes(end) } }, extra));
    let m;
    const links = /(^|[\s(])(https?:\/\/[^\s<>"]+)/g;
    while ((m = links.exec(text))) {
      let uri = m[2].replace(/[.,;:!?'"]+$/, "");
      // A closing bracket that opens nowhere in the link is the text's.
      if (uri.endsWith(")") && !uri.includes("(")) uri = uri.slice(0, -1);
      const start = m.index + m[1].length;
      if (/^https?:\/\/[^/\s]+\.[^/\s]/.test(uri)) add(start, start + uri.length, { features: [{ $type: "app.bsky.richtext.facet#link", uri: uri }] });
    }
    const mentions = /(^|[\s(])@([a-zA-Z0-9.-]+)/g;
    while ((m = mentions.exec(text))) {
      const handle = m[2].replace(/\.+$/, "");
      const start = m.index + m[1].length;
      if (HANDLE_RE.test(handle.toLowerCase())) add(start, start + 1 + handle.length, { handle: handle.toLowerCase() });
    }
    const tags = /(^|\s)[#＃]([^\s#＃]+)/gu;
    while ((m = tags.exec(text))) {
      const tag = m[2].replace(/[.,;:!?'")\]]+$/u, "");
      const start = m.index + m[1].length;
      if (tag && !/^\d+$/.test(tag) && [...tag].length <= 64) add(start, start + 1 + tag.length, { features: [{ $type: "app.bsky.richtext.facet#tag", tag: tag }] });
    }
    return found.sort((a, b) => a.index.byteStart - b.index.byteStart);
  }
  function graphemes(text) {
    return typeof Intl === "object" && typeof Intl.Segmenter === "function" ? [...new Intl.Segmenter().segment(text)].length : [...text].length;
  }
  // A picture within Bluesky's size limit: made smaller (as a JPEG) if it's
  // too big. {blob, width, height}
  async function fitPicture(file) {
    let bitmap = null;
    try { bitmap = await createImageBitmap(file); } catch (e) {}
    const size = bitmap ? { width: bitmap.width, height: bitmap.height } : {};
    if (file.size <= IMAGE_BYTES) return Object.assign({ blob: file }, size);
    if (!bitmap) throw new Error("That picture is too big for Bluesky.");
    for (const [side, quality] of [[2000, 0.85], [2000, 0.7], [1600, 0.7], [1200, 0.7], [1000, 0.6]]) {
      const scale = Math.min(1, side / Math.max(bitmap.width, bitmap.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      const draw = canvas.getContext("2d");
      draw.fillStyle = "#fff"; // JPEG has no transparency
      draw.fillRect(0, 0, canvas.width, canvas.height);
      draw.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", quality));
      if (blob && blob.size <= IMAGE_BYTES) return { blob: blob, width: canvas.width, height: canvas.height };
    }
    throw new Error("That picture is too big for Bluesky.");
  }

  // Acting as the user's own account: their PDS does it.

  // What the account did to a post, from a post view fetched as it.
  function viewerOf(view, did) {
    const v = obj(obj(view).viewer);
    return {
      did: did, like: typeof v.like === "string" ? v.like : null, repost: typeof v.repost === "string" ? v.repost : null,
      replyDisabled: v.replyDisabled === true, embeddingDisabled: v.embeddingDisabled === true,
    };
  }
  // A post as the account sees it: its ref, its thread's root, and what the
  // account did to it.
  function foundOf(view, did) {
    view = obj(view);
    const ref = { uri: str(view.uri), cid: str(view.cid) };
    const root = obj(obj(obj(view.record).reply).root);
    return Object.assign(viewerOf(view, did), {
      ref: ref, root: typeof root.uri === "string" && typeof root.cid === "string" ? { uri: root.uri, cid: root.cid } : ref,
    });
  }
  function recordPath(uri) {
    const m = /^at:\/\/([^/]+)\/([^/]+)\/([^/]+)$/.exec(uri);
    return m ? { repo: m[1], collection: m[2], rkey: m[3] } : null;
  }

  // login: {did}; its latest tokens are read for each request. Errors are
  // the server's words.
  const onPds = {
    // method: an XRPC method; opts: {params (an object, or [name, value]
    // pairs), json, blob (sent as it is), timeout}.
    async call(login, method, opts) {
      opts = opts || {};
      for (let tries = 0; ; tries++) {
        const current = blueskyLogins.get(login.did);
        if (!current) throw new Error("Sign in to your Bluesky account again.");
        const url = current.pds + "/xrpc/" + method + (opts.params ? "?" + new URLSearchParams(opts.params) : "");
        const headers = {};
        let body;
        if (opts.json) { headers["Content-Type"] = "application/json"; body = JSON.stringify(opts.json); }
        else if (opts.blob) { headers["Content-Type"] = opts.blob.type || "application/octet-stream"; body = opts.blob; }
        const request = { method: body === undefined ? "GET" : "POST", headers: headers, body: body, timeout: opts.timeout || 30000 };
        let res;
        if (current.kind === "oauth") {
          const keys = await dpopKey(current.key);
          if (!keys) {
            blueskyLogins.drop(current.did);
            throw new Error("Your sign-in to @" + current.handle + " isn't in this browser any more. Sign in to it again.");
          }
          headers.Authorization = "DPoP " + current.access;
          res = await withDpop(keys, url, request, current.access);
        } else {
          headers.Authorization = "Bearer " + current.access;
          res = await askUrl(url, request);
        }
        if (tries === 0 && await this.expired(res)) { await blueskyLogins.renew(current.did); continue; }
        return answerOf(res, current.pds);
      }
    },
    async expired(res) {
      if (res.status !== 400 && res.status !== 401) return false;
      if (/invalid_token/.test(res.headers.get("WWW-Authenticate") || "")) return true;
      try {
        const error = str(obj(await res.clone().json()).error);
        return error === "ExpiredToken" || error === "invalid_token" || (res.status === 401 && error === "InvalidToken");
      } catch (e) { return false; }
    },
    // Post views as the account sees them (25 at most).
    async posts(login, uris) {
      const data = await this.call(login, "app.bsky.feed.getPosts", { params: uris.map((u) => ["uris", u]) });
      return list(data.posts).filter((v) => isObject(v) && typeof v.uri === "string");
    },
    // Whom the account follows, newest first, as the bridge's Following.
    async timeline(login, cursor) {
      const data = await this.call(login, "app.bsky.feed.getTimeline", { params: Object.assign({ limit: DIRECT_PAGE }, cursor ? { cursor: cursor } : {}) });
      const posts = list(data.feed).filter(isObject).map((item) => {
        const post = directPost(item.post, item.reason, item.reply);
        if (post) post.viewer = viewerOf(item.post, login.did);
        return post;
      }).filter(Boolean);
      return { posts: posts, cursor: data.cursor || null, needs_profile: false };
    },
    async create(login, collection, record) {
      const made = await this.call(login, "com.atproto.repo.createRecord", { json: { repo: login.did, collection: collection, record: record } });
      if (typeof made.uri !== "string") throw new Error("Bluesky didn't take it.");
      return made.uri;
    },
    async remove(login, uri) {
      const at = recordPath(uri);
      if (!at || at.repo !== login.did) return;
      await this.call(login, "com.atproto.repo.deleteRecord", { json: { repo: login.did, collection: at.collection, rkey: at.rkey } });
    },
    like(login, ref) { return this.create(login, "app.bsky.feed.like", { $type: "app.bsky.feed.like", subject: ref, createdAt: new Date().toISOString() }); },
    repost(login, ref) { return this.create(login, "app.bsky.feed.repost", { $type: "app.bsky.feed.repost", subject: ref, createdAt: new Date().toISOString() }); },
    async upload(login, blob) {
      const data = await this.call(login, "com.atproto.repo.uploadBlob", { blob: blob, timeout: 120000 });
      if (!isObject(data.blob)) throw new Error("Bluesky didn't take the file.");
      return data.blob;
    },
    // A picture, as an images embed.
    async picture(login, file) {
      const fitted = await fitPicture(file);
      const image = { alt: "", image: await this.upload(login, fitted.blob) };
      if (fitted.width && fitted.height) image.aspectRatio = { width: fitted.width, height: fitted.height };
      return { $type: "app.bsky.embed.images", images: [image] };
    },
    // A token from the account's PDS for another service to call one
    // method as the account.
    async serviceToken(login, aud, lxm, seconds) {
      const params = { aud: aud, lxm: lxm };
      if (seconds) params.exp = String(Math.floor(Date.now() / 1000) + seconds);
      const data = await this.call(login, "com.atproto.server.getServiceAuth", { params: params });
      if (typeof data.token !== "string" || !data.token) throw new Error("Your account's server didn't let this widget send a video.");
      return data.token;
    },
    // A call to Bluesky's video service, with a service token as a plain
    // Bearer token (no DPoP: it isn't the PDS).
    async videoService(method, params, opts) {
      opts = opts || {};
      const headers = Object.assign({}, opts.headers);
      if (opts.token) headers.Authorization = "Bearer " + opts.token;
      return askUrl(VIDEO_SERVICE + "/xrpc/" + method + (params ? "?" + new URLSearchParams(params) : ""), {
        method: opts.body === undefined ? "GET" : "POST", headers: headers, body: opts.body, timeout: opts.timeout,
      });
    },
    // A video (an MP4 File), as a video embed, made playable by Bluesky's
    // video service; size: {width, height} or null; alt: its description.
    async video(login, file, size, alt) {
      videoFits(file);
      const current = blueskyLogins.get(login.did);
      if (!current) throw new Error("Sign in to your Bluesky account again.");
      // Whether Bluesky takes a video from the account now, in its words.
      const limitsToken = await this.serviceToken(login, VIDEO_SERVICE_DID, "app.bsky.video.getUploadLimits");
      const limits = await answerOf(await this.videoService("app.bsky.video.getUploadLimits", null, { token: limitsToken }), VIDEO_SERVICE);
      if (limits.canUpload !== true) throw new Error(str(limits.message) || "Bluesky isn't taking videos from @" + current.handle + " right now. Try again later.");
      if (typeof limits.remainingDailyBytes === "number" && file.size > limits.remainingDailyBytes) {
        throw new Error("That video is more than @" + current.handle + " can still upload to Bluesky today.");
      }
      // The video service puts the result on the PDS as the account.
      const token = await this.serviceToken(login, "did:web:" + new URL(current.pds).hostname, "com.atproto.repo.uploadBlob", VIDEO_TOKEN_SECONDS);
      const name = Array.from(crypto.getRandomValues(new Uint8Array(8)), (b) => b.toString(16).padStart(2, "0")).join("") + ".mp4";
      const res = await this.videoService("app.bsky.video.uploadVideo", { did: login.did, name: name }, {
        token: token, headers: { "Content-Type": "video/mp4" }, body: file, timeout: VIDEO_WAIT_MS,
      });
      let data = {};
      try { data = obj(await res.json()); } catch (e) {}
      // Its job's status, bare or wrapped. An error answer that still names
      // a job (the same video, sent before) is followed all the same.
      let job = isObject(data.jobStatus) ? data.jobStatus : data;
      if (typeof job.jobId !== "string" || !job.jobId) {
        const said = str(data.message) || str(data.error);
        throw new AccountRefused(hostName(VIDEO_SERVICE) + (said ? ": " + said : " answered " + res.status + "."), res.status, str(data.error));
      }
      const jobId = job.jobId, until = Date.now() + VIDEO_WAIT_MS;
      let asked = false, lastError = null;
      while (!(job.state === "JOB_STATE_COMPLETED" && isObject(job.blob))) {
        if (job.state === "JOB_STATE_FAILED") {
          throw new Error(VIDEO_FAILURES[str(job.error)] || VIDEO_FAILURES[str(job.failureCode)] || str(job.message) || "Bluesky couldn't process that video.");
        }
        if (job.state === "JOB_STATE_COMPLETED" && asked) throw new Error("Bluesky didn't take the video.");
        if (Date.now() > until) throw lastError || new Error("Bluesky is taking too long with that video. Try again later.");
        await new Promise((resolve) => setTimeout(resolve, VIDEO_POLL_MS));
        // A failed check is asked again, until the time is up.
        try {
          const status = await answerOf(await this.videoService("app.bsky.video.getJobStatus", { jobId: jobId }), VIDEO_SERVICE);
          if (isObject(status.jobStatus)) { job = status.jobStatus; asked = true; }
        } catch (e) { lastError = e; }
      }
      const embed = { $type: "app.bsky.embed.video", video: job.blob };
      if (alt) embed.alt = alt;
      if (size && size.width > 0 && size.height > 0) embed.aspectRatio = { width: Math.round(size.width), height: Math.round(size.height) };
      return embed;
    },
    // A post of the account's: words, with their links, mentions (each
    // looked up, and left plain if it can't be) and tags; extra: {reply,
    // embed}. Its at:// address.
    async post(login, text, extra) {
      if (graphemes(text) > POST_GRAPHEMES) throw new Error("A Bluesky post can be " + POST_GRAPHEMES + " characters at most.");
      const facets = [];
      for (const facet of textFacets(text)) {
        if (!facet.handle) { facets.push(facet); continue; }
        const did = await this.call(login, "com.atproto.identity.resolveHandle", { params: { handle: facet.handle } }).then((d) => str(d.did), () => "");
        if (DID_RE.test(did)) facets.push({ index: facet.index, features: [{ $type: "app.bsky.richtext.facet#mention", did: did }] });
      }
      const record = { $type: "app.bsky.feed.post", text: text, createdAt: new Date().toISOString() };
      if (facets.length) record.facets = facets;
      if (extra && extra.reply) record.reply = extra.reply;
      if (extra && extra.embed) record.embed = extra.embed;
      return this.create(login, "app.bsky.feed.post", record);
    },
  };
