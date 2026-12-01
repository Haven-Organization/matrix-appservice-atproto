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
