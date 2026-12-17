// Runs a bundled copy's page/loader.js (widget_ui.export_bundle) in a small
// fake page, for tests/test_widget_page.py:
//
//   node widget_loader_harness.js <loader.js> '<scenario as JSON>'
//
// and prints what it did as JSON. The scenario says what the page and the
// network answer: "user", "config" (config.json, null for none), "manifest"
// (an object, "timeout" or "fail"), "flagged" (sessionStorage already says
// to use the bundled page), "noStorage", "loading" (the page isn't parsed
// yet), "protocol" (the page's), "sameOriginParent", "sealed" (a frame
// without an origin, with its parameters after "#") and "host" (the app
// around one: its "origin", what it answers in "start", null for nothing,
// which it gives on the port it was sent), and for scripts and stylesheets by URL: "fail" (error event),
// "hang" (never answers) and "noBoot" (loads but never starts). Timers run
// on a fake clock, so timeouts take no real time.
"use strict";
const fs = require("fs");
const vm = require("vm");

const [loaderPath, scenarioJson] = process.argv.slice(2);
const scenario = JSON.parse(scenarioJson);
const has = (key, url) => (scenario[key] || []).some((part) => url.endsWith(part));
const log = { styles: [], scripts: [], fetches: [], reloaded: false, reloadedAt: null, events: [] };

let now = 0;
let timers = [];
let nextTimer = 1;
function setTimeoutFake(fn, ms) {
  const id = nextTimer++;
  timers.push({ id, at: now + (ms || 0), fn });
  return id;
}
function clearTimeoutFake(id) { timers = timers.filter((t) => t.id !== id); }
const later = (fn) => setImmediate(fn);

const storage = new Map((scenario.flagged ? [["widget-bundled-only https://bridge.example.org", "1"]] : [])
  .concat(Object.entries(scenario.storage || {})));
const sessionStorage = {
  getItem(key) { if (scenario.noStorage) throw new Error("denied"); return storage.has(key) ? storage.get(key) : null; },
  setItem(key, value) { if (scenario.noStorage) throw new Error("denied"); storage.set(key, String(value)); },
  removeItem(key) { if (scenario.noStorage) throw new Error("denied"); storage.delete(key); },
};

const listeners = {};
const rootStyle = { visibility: "", removeProperty(name) { this[name] = ""; } };
function element(tag) {
  return { tag, removed: false, remove() { this.removed = true; log.events.push("remove " + (this.href || this.src)); } };
}
function append(node) {
  if (node.tag === "link") {
    log.styles.push(node);
    log.events.push("style " + node.href);
    if (has("hang", node.href)) return;
    later(() => (has("fail", node.href) ? node.onerror : node.onload)());
  } else if (node.tag === "script") {
    log.scripts.push(node);
    log.events.push("script " + node.src + " at " + now);
    if (has("hang", node.src)) return;
    later(() => {
      if (has("fail", node.src)) { if (node.onerror) node.onerror(); return; }
      if (!has("noBoot", node.src)) context.__widgetBooted = true;
      if (node.onload) node.onload();
    });
  }
}
const document = {
  readyState: scenario.loading ? "loading" : "complete",
  documentElement: { style: rootStyle },
  head: { appendChild: append },
  body: { appendChild: append },
  createElement: element,
  addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
};

function response(status, body) {
  return { ok: status >= 200 && status < 300, status, json: async () => body };
}
function fetchFake(url, options) {
  log.fetches.push(url);
  if (url === "config.json") {
    return Promise.resolve(scenario.config === null || scenario.config === undefined ? response(404, null) : response(200, scenario.config));
  }
  if (url.endsWith("/widget/bundle/manifest.json")) {
    if (scenario.manifest === "fail") return Promise.resolve(response(500, null));
    if (scenario.manifest === "timeout") {
      return new Promise((resolve, reject) => {
        if (options && options.signal) options.signal.addEventListener("abort", () => reject(new Error("aborted")));
      });
    }
    return Promise.resolve(response(200, scenario.manifest));
  }
  return Promise.resolve(response(404, null));
}

const query = "user=" + encodeURIComponent(scenario.user || "");
const host = scenario.host || {};
const posted = [];
const messages = [];
let forgets = false;
const parent = {
  get document() { if (scenario.sameOriginParent) return {}; throw new Error("denied"); },
  postMessage(data, to, ports) {
    posted.push(Object.assign({}, data, { to }));
    if (!host.start) return;
    later(() => ports[0].other.onmessage({ data: Object.assign({ type: "haven.widget.start" }, host.start) }));
  },
};
function setIntervalFake(fn, ms) {
  const id = nextTimer++;
  const again = () => { timers.push({ id, at: now + ms, fn: () => { again(); fn(); } }); };
  again();
  return id;
}
class MessageChannelFake {
  constructor() {
    this.port1 = { close() {}, postMessage(data) { posted.push(Object.assign({}, data, { to: "port" })); } };
    this.port2 = { other: this.port1 };
  }
}
const context = {
  MessageChannel: MessageChannelFake, crypto: { randomUUID: () => "p1" },
  document, sessionStorage, parent, Event: class { constructor(type) { this.type = type; } },
  origin: scenario.sealed ? "null" : "https://widget.example.org",
  addEventListener(name, fn) { if (name === "message") messages.push(fn); },
  removeEventListener(name, fn) { if (messages.includes(fn)) messages.splice(messages.indexOf(fn), 1); },
  dispatchEvent(e) { if (e.type === "widget-forgets") forgets = true; },
  setInterval: setIntervalFake, clearInterval: clearTimeoutFake,
   fetch: fetchFake, URL, URLSearchParams, Promise, AbortController,
  setTimeout: setTimeoutFake, clearTimeout: clearTimeoutFake,
  location: { protocol: scenario.protocol || "https:", search: scenario.sealed ? "" : "?" + query,
    hash: scenario.sealed ? "#" + query + "&key=k1&host=" + encodeURIComponent(host.origin || "") : "", reload() { log.reloaded = true; log.reloadedAt = now; } },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync(loaderPath, "utf8"), context, { filename: "loader.js" });

// Lets promises and fake loads settle, then runs the next timer, until
// nothing is left (or the page reloaded).
function settle() { return new Promise((resolve) => { let n = 20; const step = () => (--n ? setImmediate(step) : resolve()); step(); }); }
(async () => {
  await settle();
  if (scenario.loading) {
    document.readyState = "interactive";
    (listeners.DOMContentLoaded || []).forEach((fn) => fn());
    await settle();
  }
  for (let i = 0; i < 80 && timers.length && !log.reloaded; i++) {
    timers.sort((a, b) => a.at - b.at);
    const timer = timers.shift();
    now = timer.at;
    timer.fn();
    await settle();
  }
  // As the page would use it, once started.
  const local = scenario.sealed ? Object.fromEntries([...Array(context.localStorage.length)].map((_, i) => context.localStorage.key(i)).map((k) => [k, context.localStorage.getItem(k)])) : null;
  if (scenario.sealed) { context.localStorage.setItem("b", "2"); context.localStorage.removeItem("b"); context.localStorage.removeItem("none"); }
  process.stdout.write(JSON.stringify({
    local, posted, forgets, text: document.body.textContent || "",
    styles: log.styles.map((s) => ({ href: s.href, removed: s.removed })),
    scripts: log.scripts.map((s) => s.src),
    fetches: log.fetches,
    reloaded: log.reloaded,
    reloadedAt: log.reloadedAt,
    storage: Object.fromEntries(storage),
    visible: rootStyle.visibility !== "hidden",
    booted: !!context.__widgetBooted,
    events: log.events,
  }));
})();
