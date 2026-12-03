// Frontend unit tests: run with `node --test tests/` (pytest runs them too, see test_frontend.py).
// static/app.js is a plain browser script, so load it into a sandbox with a stub DOM
// and pull out the pure helpers.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const src = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const el = () => ({ hidden: false, textContent: "", innerHTML: "", value: "", addEventListener() {}, querySelector: () => null, focus() {} });
// Timers inside app.js never run on their own; tests fire them by hand.
const timers = new Map();
let timerId = 0;
const session = new Map();
const nav = { reloads: 0 };
const ctx = vm.createContext({
  URL, atob, Blob,
  setTimeout: (fn, ms) => { timers.set(++timerId, { fn, ms }); return timerId; },
  clearTimeout: h => timers.delete(h),
  sessionStorage: {
    getItem: k => session.get(k) ?? null,
    setItem: (k, v) => session.set(k, String(v)),
    removeItem: k => session.delete(k),
  },
  location: { reload() { nav.reloads++; } },
  document: {
    addEventListener() {},
    querySelector: el,
    querySelectorAll: () => [],
    documentElement: { style: { setProperty() {}, removeProperty() {} } },
  },
});
vm.runInContext(src, ctx, { filename: "app.js" });
const { esc, money, host, inkFor, colorOf, SORTS, itemHTML, state, api, selectPerson, isAuthFailure, shouldRefresh,
        visibleItems, occasionsIn, canAddIdea, linkFill, linkOfferLabel, dataUrlBlob, createPendingDeletes,
        pendingDeletes, deleteWithUndo, undoDelete, toast, UNDO_MS, aboutHTML, dropOrder, dropBefore, dropItem } =
  vm.runInContext(`({ esc, money, host, inkFor, colorOf, SORTS, itemHTML, state, api, selectPerson, isAuthFailure,
                      shouldRefresh, visibleItems, occasionsIn, canAddIdea, linkFill, linkOfferLabel,
                      dataUrlBlob, createPendingDeletes, pendingDeletes, deleteWithUndo, undoDelete, toast,
                      UNDO_MS, aboutHTML, dropOrder, dropBefore, dropItem })`, ctx);

const item = (over = {}) => ({
  id: 1, person_id: 1, name: "Thing", kind: "online", url: null, store: null, price: null, priority: 2,
  notes: null, position: 0, created_at: 1700000000, purchased: false, purchased_by: null,
  purchased_at: null, mine: false, removed_by_owner: false, photo_url: null, thumb_url: null, occasion: null,
  secret: false, my_idea: false, created_by: "Dad", reserved_by: null, reserved_at: null, reserved_mine: false,
  archived_at: null, ...over,
});
const as = (role, isMe = false) => {
  state.me = { role, name: "Tester", source: "cloudflare", email: "tester@example.com" };
  state.person = { id: 1, name: "Alex", is_me: isMe };
};
const names = list => list.map(i => i.name).join("");

test("esc escapes every HTML-significant character", () => {
  assert.equal(esc(`<a href="x" title='y'>&</a>`), "&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;");
  assert.equal(esc(null), "");
  assert.equal(esc(undefined), "");
  assert.equal(esc(0), "0");
});

test("money formats to two decimals and blanks out missing prices", () => {
  assert.equal(money(null), "");
  assert.equal(money(undefined), "");
  assert.match(money(5), /^\$5[.,]00$/);
  assert.match(money(0), /^\$0[.,]00$/);
});

test("host shows the bare domain and survives junk", () => {
  assert.equal(host("https://www.amazon.com/dp/B08?x=1"), "amazon.com");
  assert.equal(host("https://shop.example.co.uk:8443/a"), "shop.example.co.uk");
  assert.equal(host("not a url"), "");
  assert.equal(host(null), "");
});

test("inkFor picks readable text for light and dark tab colors", () => {
  assert.equal(inkFor("#000000"), "#ffffff");
  assert.equal(inkFor("#1f4d3a"), "#ffffff");
  assert.equal(inkFor("#ffffff"), "#1d2420");
  assert.equal(inkFor("#ffe066"), "#1d2420");
  assert.equal(colorOf(null), "#1f4d3a");
  assert.equal(colorOf({ color: "#abcdef" }), "#abcdef");
});

test("sorts", () => {
  const a = item({ id: 1, name: "banana", price: 10, priority: 3, position: 2, created_at: 5 });
  const b = item({ id: 2, name: "Apple", price: null, priority: 1, position: 0, created_at: 9 });
  const c = item({ id: 3, name: "cherry", price: 2.5, priority: 3, position: 1, created_at: 1, kind: "store", store: "Target" });
  const by = k => names([a, b, c].sort(SORTS[k]));
  assert.equal(by("manual"), "Applecherrybanana");
  assert.equal(by("priority"), "Applecherrybanana"); // ties fall back to manual order
  assert.equal(by("price-asc"), "cherrybananaApple"); // unpriced last
  assert.equal(by("price-desc"), "bananacherryApple"); // unpriced last here too
  assert.equal(by("name"), "Applebananacherry"); // case-insensitive
  assert.equal(by("newest"), "Applebananacherry");
  assert.equal(names([c, a].sort(SORTS.where)), "bananacherry"); // online before in-store
});

test("item markup escapes everything users can type", () => {
  as("editor");
  const evil = `"><script>alert(1)</script><img src=x onerror=alert(1)>`;
  const html = itemHTML(item({
    name: evil, notes: evil, url: `https://example.com/?q=${evil}`, purchased: true, purchased_by: evil,
    purchased_at: 1700000000, thumb_url: `/photos/1/thumb?v=1${evil}`,
  }), true) + itemHTML(item({ kind: "store", store: evil, name: evil }), true);
  assert.ok(!/<script|<img src=x|onerror=alert\(1\)>/.test(html), html);
  assert.ok(html.includes("&lt;script&gt;"));
});

test("links open safely in a new tab; in-store items are not links", () => {
  as("shopper");
  const html = itemHTML(item({ url: "https://example.com/p" }), false);
  assert.ok(html.includes('href="https://example.com/p" target="_blank" rel="noopener noreferrer"'));
  assert.ok(!itemHTML(item({ kind: "store", store: "Target", url: "https://example.com" }), false).includes("<a "));
});

test("shoppers can mark purchased but get no editing controls", () => {
  as("shopper");
  const html = itemHTML(item(), true);
  assert.ok(html.includes('data-act="buy"'));
  for (const act of ["edit", "del", "up", "down"]) assert.ok(!html.includes(`data-act="${act}"`), act);
});

test("undo is offered only to the buyer or an editor", () => {
  const bought = { purchased: true, purchased_by: "Grandma", purchased_at: 1700000000 };
  as("shopper");
  assert.ok(!itemHTML(item(bought), false).includes('data-act="unbuy"'));
  assert.ok(itemHTML(item({ ...bought, mine: true }), false).includes('data-act="unbuy"'));
  assert.ok(itemHTML(item(bought), false).includes("Got by Grandma"));
  as("editor");
  assert.ok(itemHTML(item(bought), false).includes('data-act="unbuy"'));
});

test("the owner's own tab shows no purchase controls or purchase state", () => {
  as("editor", true);
  // the server strips these fields for owners; the markup must not add anything back even if one slipped through
  const html = itemHTML(item({ purchased: true, purchased_by: "Grandma", purchased_at: 1700000000, mine: true }), true);
  for (const leak of ['data-act="buy"', 'data-act="unbuy"', "Got by", "Grandma"]) assert.ok(!html.includes(leak), leak);
  assert.ok(html.includes('data-act="edit"'));
});

test("move buttons only in manual order, and not on purchased items", () => {
  as("editor");
  assert.ok(itemHTML(item(), true).includes('data-act="up"'));
  assert.ok(!itemHTML(item(), false).includes('data-act="up"'));
  assert.ok(!itemHTML(item({ purchased: true, purchased_by: "G", purchased_at: 1 }), true).includes('data-act="up"'));
});

const acts = html => [...html.matchAll(/data-act="(\w+)"/g)].map(m => m[1]);

test("open items offer Reserve beside Mark purchased", () => {
  as("shopper");
  assert.deepEqual(acts(itemHTML(item(), false)), ["buy", "reserve"]);
});

test("someone else's reservation blocks buying; only an editor can release it", () => {
  const held = { reserved_by: "Grandma", reserved_at: 1700000000 };
  as("shopper");
  const html = itemHTML(item(held), false);
  assert.ok(html.includes("Reserved by Grandma"));
  assert.deepEqual(acts(html), []);
  as("editor");
  assert.deepEqual(acts(itemHTML(item(held), false)), ["release", "edit", "del"]);
});

test("the reserver can mark purchased or release", () => {
  as("shopper");
  assert.deepEqual(acts(itemHTML(item({ reserved_by: "Me", reserved_at: 1, reserved_mine: true }), false)), ["buy", "release"]);
});

test("the owner's own tab shows no reservation controls or state", () => {
  as("editor", true);
  const html = itemHTML(item({ reserved_by: "Grandma", reserved_at: 1, reserved_mine: true }), false);
  for (const leak of ['data-act="reserve"', 'data-act="release"', "Reserved by", "Grandma"]) assert.ok(!html.includes(leak), leak);
});

test("secret ideas are labelled, and their author can edit them but not reorder", () => {
  as("shopper");
  const evil = "<b>x</b>";
  const html = itemHTML(item({ secret: true, my_idea: true, created_by: evil }), true);
  assert.ok(html.includes("Secret idea from &lt;b&gt;x&lt;/b&gt;") && html.includes('class="item secret'));
  assert.deepEqual(acts(html), ["buy", "reserve", "edit", "del"]);
  assert.deepEqual(acts(itemHTML(item({ secret: true, created_by: "Dad" }), true)), ["buy", "reserve"]);
});

test("only signed-in visitors to someone else's tab can add secret ideas", () => {
  as("shopper");
  assert.equal(canAddIdea(state.person), true);
  assert.equal(canAddIdea({ ...state.person, is_me: true }), false);
  assert.equal(canAddIdea(null), false);
  state.me = { role: "editor", name: "Home", source: "lan", email: null };
  assert.equal(canAddIdea(state.person), false);
});

test("editors can archive purchased items, and restore them from History", () => {
  const bought = { purchased: true, purchased_by: "Grandma", purchased_at: 1700000000 };
  as("editor");
  assert.ok(acts(itemHTML(item(bought), false)).includes("archive"));
  assert.deepEqual(acts(itemHTML(item({ ...bought, archived_at: 1700000500 }), false)), ["restore", "del"]);
  as("shopper");
  assert.ok(!acts(itemHTML(item(bought), false)).includes("archive"));
});

test("History shows the owner who gave each gift, without restore", () => {
  as("editor", true);
  const html = itemHTML(item({ purchased: true, purchased_by: "Grandma", purchased_at: 1700000000, archived_at: 1700000500 }), false);
  assert.ok(html.includes("Given by Grandma"));
  assert.ok(!html.includes('data-act="restore"'));
});

test("occasion tags are escaped and drive the filter", () => {
  as("shopper");
  assert.ok(itemHTML(item({ occasion: "<i>Xmas</i>" }), false).includes('<span class="tag">&lt;i&gt;Xmas&lt;/i&gt;</span>'));
  const list = [item({ id: 1, name: "a", occasion: "birthday" }), item({ id: 2, name: "b", occasion: "Christmas" }),
                item({ id: 3, name: "c", occasion: "Christmas", purchased: true }), item({ id: 4, name: "d" })];
  assert.equal(occasionsIn(list).join(), "birthday,Christmas");
  assert.equal(names(visibleItems(list, { sortKey: "manual", occasion: "Christmas" })), "bc");
  assert.equal(names(visibleItems(list, { sortKey: "manual", occasion: "Christmas", showBought: false })), "b");
  assert.equal(names(visibleItems(list, { sortKey: "name" })), "abdc"); // purchased still sink
  assert.equal(names(visibleItems([list[3], list[0]], {})), "da"); // no sort key keeps the server's order
});

test("priority stars: 1 is three stars, 3 is one", () => {
  as("shopper");
  const stars = p => itemHTML(item({ priority: p }), false).match(/★+/)[0].length;
  assert.deepEqual([stars(1), stars(2), stars(3)], [3, 2, 1]);
});

// ------------------------------------------------------------ refresh and expired sessions
const reply = (status, body, type = "basic") => ({
  status, type, ok: status >= 200 && status < 300,
  json: async () => { if (body === undefined) throw new SyntaxError("not JSON"); return body; },
});
const ACCESS_REDIRECT = reply(0, undefined, "opaqueredirect"); // what fetch sees when Access bounces to its login
const serve = (...replies) => {
  const seen = [];
  ctx.fetch = async (path, init) => { seen.push(init); return replies.shift(); };
  return seen;
};
const settled = p => Promise.race([p.then(() => "resolved", () => "rejected"), new Promise(r => setTimeout(r, 20, "pending"))]);
const fresh = () => { session.clear(); nav.reloads = 0; };

test("auth failures are a redirect from Access, a 401, or the server's sign-in 403", () => {
  const fail = (status, message = "x") => Object.assign(new Error(message), { status });
  assert.ok(isAuthFailure(fail(0)));
  assert.ok(isAuthFailure(fail(401)));
  assert.ok(isAuthFailure(fail(403, "Cloudflare Access sign-in required.")));
  assert.ok(!isAuthFailure(fail(403, "Only editors can do that.")));
  assert.ok(!isAuthFailure(fail(403, "That's your own list — no peeking!")));
  assert.ok(!isAuthFailure(fail(400)));
  // offline: a reload would only swap the list for the browser's error page
  assert.ok(!isAuthFailure(new TypeError("Failed to fetch")));
});

test("refresh on return only when the list is stale, the page visible and nothing is open", () => {
  const ok = { visible: true, dialogOpen: false, busy: false, loadedAt: 1_000_000, now: 1_031_000 };
  assert.equal(shouldRefresh(ok), true);
  assert.equal(shouldRefresh({ ...ok, now: ok.loadedAt + 5_000 }), false);
  assert.equal(shouldRefresh({ ...ok, visible: false }), false);
  assert.equal(shouldRefresh({ ...ok, dialogOpen: true }), false);
  assert.equal(shouldRefresh({ ...ok, busy: true }), false);
  assert.equal(shouldRefresh({ ...ok, loadedAt: 0 }), false); // still booting, or boot failed
});

test("requests don't follow redirects, so an Access login bounce is visible", async () => {
  fresh();
  const seen = serve(reply(200, { ok: true }));
  await api("/api/me");
  assert.equal(seen[0].redirect, "manual");
});

test("an expired session reloads the page once, then reports the error instead of looping", async () => {
  fresh();
  serve(ACCESS_REDIRECT, ACCESS_REDIRECT);
  assert.equal(await settled(api("/api/people")), "pending"); // the page is going away: no toast, nothing cleared
  assert.equal(nav.reloads, 1);
  const again = api("/api/people");
  assert.equal(await settled(again), "rejected");
  await assert.rejects(again, e => e.status === 0 && /sign/i.test(e.message));
  assert.equal(nav.reloads, 1);
});

test("a successful request re-arms the reload", async () => {
  fresh();
  serve(reply(403, { error: "Cloudflare Access sign-in required." }), reply(200, []),
        reply(403, { error: "Cloudflare Access sign-in required." }));
  api("/api/people");
  await api("/api/people");
  assert.equal(await settled(api("/api/people")), "pending");
  assert.equal(nav.reloads, 2);
});

test("other errors are thrown with their message and never reload", async () => {
  fresh();
  serve(reply(403, { error: "Only editors can do that." }), reply(500, undefined));
  await assert.rejects(api("/api/items/1", { method: "DELETE", body: {} }), { message: "Only editors can do that." });
  await assert.rejects(api("/api/people"), { message: "Request failed (500)" });
  assert.equal(nav.reloads, 0);
});

test("no reload when the guard can't be stored, so it can't loop", async () => {
  fresh();
  const { setItem } = ctx.sessionStorage;
  ctx.sessionStorage.setItem = () => { throw new Error("blocked"); };
  try {
    serve(ACCESS_REDIRECT);
    assert.equal(await settled(api("/api/people")), "rejected");
    assert.equal(nav.reloads, 0);
  } finally { ctx.sessionStorage.setItem = setItem; }
});

test("a slow response for a tab you've left doesn't replace the tab you're on", async () => {
  fresh();
  const pending = [];
  ctx.fetch = () => new Promise(res => pending.push(res));
  state.me = { role: "shopper", name: "Tester", source: "cloudflare" };
  state.people = [{ id: 1, name: "Alex" }, { id: 2, name: "Sam" }];
  const first = selectPerson(1), second = selectPerson(2);
  await new Promise(r => setTimeout(r, 0));
  pending[1](reply(200, { person: { id: 2, name: "Sam" }, items: [item({ name: "for Sam" })] }));
  await second;
  pending[0](reply(200, { person: { id: 1, name: "Alex" }, items: [item({ name: "for Alex" })] }));
  await first;
  assert.equal(state.person.name, "Sam");
  assert.equal(names(state.items), "for Sam");
});

test("link preview fills only fields that are still empty", () => {
  const found = { title: "Orchid", price: 49.5, image: "data:image/jpeg;base64,AAAA" };
  const empty = { name: "", price: "", hasPhoto: false };
  assert.deepEqual({ ...linkFill(found, empty) }, { name: "Orchid", price: "49.50", image: found.image });
  assert.deepEqual({ ...linkFill(found, { name: "My words", price: " 12 ", hasPhoto: true }) }, {});
  assert.deepEqual({ ...linkFill(found, { ...empty, name: "  " }) }, { name: "Orchid", price: "49.50", image: found.image });
  assert.deepEqual({ ...linkFill({ title: null, price: null, image: null }, empty) }, {});
  assert.deepEqual({ ...linkFill(null, empty) }, {});
  assert.deepEqual({ ...linkFill({ title: "", price: 0, image: null }, empty) }, { price: "0.00" });
});

test("link offer names what it would fill", () => {
  assert.equal(linkOfferLabel({}), "");
  assert.equal(linkOfferLabel({ price: "1.00" }), "Fill in price from the page");
  assert.equal(linkOfferLabel({ name: "x", image: "data:" }), "Fill in name and photo from the page");
  assert.equal(linkOfferLabel({ name: "x", price: "1.00", image: "data:" }), "Fill in name, price and photo from the page");
});

test("preview photos decode from data: URLs and nothing else", async () => {
  const blob = dataUrlBlob("data:image/jpeg;base64," + Buffer.from([0xff, 0xd8, 0xff, 0x00]).toString("base64"));
  assert.equal(blob.type, "image/jpeg");
  assert.deepEqual([...new Uint8Array(await blob.arrayBuffer())], [0xff, 0xd8, 0xff, 0x00]);
  assert.equal(dataUrlBlob("https://shop.example.com/a.jpg"), null);
  assert.equal(dataUrlBlob("data:image/jpeg;base64,<script>"), null);
  assert.equal(dataUrlBlob(null), null);
});

// ------------------------------------------------------------ delete with undo
// A controller with fake timers and a recording sender.
const rig = (over = {}) => {
  const log = { sent: [], settled: [], sentIds: [], pending: [], cleared: [] };
  let n = 0;
  const ctl = createPendingDeletes({
    send: (it, keepalive) => { log.sent.push([it.id, keepalive]); return over.send ? over.send(it) : Promise.resolve(); },
    onSent: id => log.sentIds.push(id),
    onSettled: (it, err) => log.settled.push([it.id, err ? err.message : null]),
    delay: 5000,
    setTimer: (fn, ms) => { const h = ++n; log.pending.push({ h, fn, ms }); return h; },
    clearTimer: h => log.cleared.push(h),
  });
  const fire = h => { if (!log.cleared.includes(h)) log.pending.find(t => t.h === h).fn(); };
  return { ctl, log, fire };
};
const tick = () => new Promise(r => setTimeout(r, 0));

test("undo cancels the delete: nothing is ever sent", async () => {
  const { ctl, log } = rig();
  ctl.start(item({ id: 7 }));
  assert.equal(log.pending[0].ms, 5000);
  assert.equal(ctl.undo(7).id, 7);
  assert.deepEqual(log.cleared, [1]);
  assert.equal(ctl.undo(7), null);
  await ctl.flush();
  assert.deepEqual(log.sent, []);
});

test("when the time is up the DELETE is sent exactly once, and it is too late to undo", async () => {
  const { ctl, log, fire } = rig();
  ctl.start(item({ id: 7 }));
  fire(1);
  await tick();
  await ctl.flush();
  assert.deepEqual(log.sent, [[7, false]]);
  assert.deepEqual(log.sentIds, [7]);
  assert.deepEqual(log.settled, [[7, null]]);
  assert.equal(ctl.undo(7), null);
  assert.equal(ctl.pending(), 0);
});

test("a second delete sends the pending one at once, then times its own", async () => {
  const { ctl, log, fire } = rig();
  ctl.start(item({ id: 1 }));
  ctl.start(item({ id: 2 }));
  assert.deepEqual(log.sent, [[1, false]]);
  assert.ok(log.cleared.includes(1)); // the first timer can no longer fire a second DELETE
  assert.equal(ctl.undo(1), null);
  assert.equal(ctl.pending(), 1);
  fire(2);
  await tick();
  assert.deepEqual(log.sent, [[1, false], [2, false]]);
});

test("hiding the page sends pending deletes immediately, with keepalive", async () => {
  const { ctl, log } = rig();
  ctl.start(item({ id: 3 }));
  await ctl.flush(true);
  assert.deepEqual(log.sent, [[3, true]]);
  assert.deepEqual(log.cleared, [1]);
  await ctl.flush(true); // pagehide after visibilitychange: nothing left to send
  assert.deepEqual(log.sent, [[3, true]]);
});

test("pending and in-flight ids are filtered out of what gets rendered", async () => {
  let finish;
  const { ctl } = rig({ send: () => new Promise(r => { finish = r; }) });
  const all = [item({ id: 1 }), item({ id: 2 }), item({ id: 3 })];
  assert.equal(ctl.hide(all).length, 3);
  ctl.start(all[0]);
  assert.deepEqual(ctl.hide(all).map(i => i.id), [2, 3]);
  ctl.flush(); // sent, but the server has not answered: a refresh now must not bring it back
  assert.deepEqual(ctl.hide(all).map(i => i.id), [2, 3]);
  finish();
  await tick();
  assert.deepEqual(ctl.hide(all).map(i => i.id), [1, 2, 3]); // settled: the server's answer decides
  ctl.start(all[1]);
  ctl.undo(2);
  assert.equal(ctl.hide(all).length, 3);
});

test("a failed DELETE is reported to onSettled, whether it rejects or throws", async () => {
  const bad = rig({ send: () => Promise.reject(new Error("Only editors can do that.")) });
  bad.ctl.start(item({ id: 1 }));
  await bad.ctl.flush();
  assert.deepEqual(bad.log.settled, [[1, "Only editors can do that."]]);
  assert.equal(bad.ctl.hide([item({ id: 1 })]).length, 1); // visible again, so the refresh shows it
  const throws = rig({ send: () => { throw new Error("boom"); } });
  throws.ctl.start(item({ id: 2 }));
  await throws.ctl.flush();
  assert.deepEqual(throws.log.settled, [[2, "boom"]]);
});

test("api passes keepalive to fetch only when asked", async () => {
  fresh();
  const seen = serve(reply(200, {}), reply(200, {}));
  await api("/api/items/1", { method: "DELETE", body: {}, keepalive: true });
  await api("/api/items/1", { method: "DELETE", body: {} });
  assert.equal(seen[0].keepalive, true);
  assert.equal("keepalive" in seen[1], false);
});

const server = (requests, tabItems) => {
  ctx.fetch = async (path, init) => {
    requests.push(`${init.method} ${path}`);
    if (path === "/api/people") return reply(200, [{ id: 1, name: "Alex", count: tabItems().length }]);
    if (path === "/api/people/1/items") return reply(200, { person: { id: 1, name: "Alex" }, items: tabItems() });
    return reply(200, {});
  };
};
const runTimers = () => { for (const [h, t] of [...timers]) { timers.delete(h); t.fn(); } };

test("Delete hides the item at once, a refresh keeps it hidden, and Undo restores it without a request", async () => {
  fresh();
  as("editor");
  const a = item({ id: 1, name: "Orchid" }), b = item({ id: 2, name: "Lamp", position: 1 });
  state.items = [a, b];
  const requests = [];
  server(requests, () => [a, b]);
  deleteWithUndo(a);
  assert.equal(names(state.items), "Lamp");
  assert.equal(pendingDeletes.pending(), 1);
  assert.equal(toast.key, 1);
  await selectPerson(1); // what a tab switch or background refresh does
  assert.equal(names(state.items), "Lamp");
  undoDelete(1);
  assert.equal(names(state.items), "LampOrchid");
  assert.equal(pendingDeletes.pending(), 0);
  runTimers();
  await tick();
  assert.deepEqual(requests, ["GET /api/people/1/items"]); // no DELETE, ever
});

test("when the undo window closes the DELETE goes out once, then the list is refreshed", async () => {
  fresh();
  as("editor");
  const a = item({ id: 1, name: "Orchid" }), b = item({ id: 2, name: "Lamp", position: 1 });
  state.items = [a, b];
  let rows = [a, b];
  const requests = [];
  server(requests, () => rows);
  deleteWithUndo(a);
  rows = [b]; // the server's side once the DELETE lands
  runTimers();
  await tick(); await tick();
  assert.equal(requests.filter(r => r.startsWith("DELETE")).join(), "DELETE /api/items/1");
  assert.equal(requests.at(-1), "GET /api/people/1/items");
  assert.equal(names(state.items), "Lamp");
  assert.equal(toast.key, null);
  undoDelete(1); // too late: does nothing
  assert.equal(names(state.items), "Lamp");
});

test("if the delayed DELETE fails, the error is shown and the item reappears from the refresh", async () => {
  fresh();
  as("editor");
  const a = item({ id: 1, name: "Orchid" });
  state.items = [a];
  const requests = [];
  server(requests, () => [a]);
  const ok = ctx.fetch;
  ctx.fetch = async (path, init) => init.method === "DELETE" ? reply(403, { error: "Only editors can do that." }) : ok(path, init);
  deleteWithUndo(a);
  assert.equal(names(state.items), "");
  runTimers();
  await tick(); await tick();
  assert.equal(names(state.items), "Orchid");
  assert.equal(pendingDeletes.hide([a]).length, 1);
});

test("a second Delete sends the first one's request at once", async () => {
  fresh();
  as("editor");
  const a = item({ id: 1, name: "Orchid" }), b = item({ id: 2, name: "Lamp", position: 1 });
  state.items = [a, b];
  const requests = [];
  server(requests, () => []);
  deleteWithUndo(a);
  deleteWithUndo(b);
  assert.equal(requests[0], "DELETE /api/items/1");
  assert.equal(requests.some(r => r === "DELETE /api/items/2"), false);
  assert.equal(names(state.items), "");
  undoDelete(2);
  assert.equal(names(state.items), "Lamp");
  await tick(); await tick();
});

test("sizes note is escaped, keeps its text, and is empty when blank", () => {
  assert.equal(aboutHTML(""), "");
  assert.equal(aboutHTML("  \n "), "");
  assert.equal(aboutHTML(null), "");
  const html = aboutHTML("Shirt: M\n<img src=x onerror=alert(1)> & \"red\"");
  assert.ok(html.includes("Shirt: M\n&lt;img src=x onerror=alert(1)&gt; &amp; &quot;red&quot;"));
  assert.ok(!html.includes("<img"));
});

// ------------------------------------------------------------ drag to reorder
test("a drop puts the dragged item just before the one it was dropped on, or last", () => {
  const ids = [1, 2, 3, 4, 5];
  assert.deepEqual(dropOrder(ids, 4, 2), [1, 4, 2, 3, 5]); // up
  assert.deepEqual(dropOrder(ids, 1, 4), [2, 3, 1, 4, 5]); // down
  assert.deepEqual(dropOrder(ids, 2, 1), [2, 1, 3, 4, 5]); // to the top
  assert.deepEqual(dropOrder(ids, 2, null), [1, 3, 4, 5, 2]); // past the last row
  assert.deepEqual(dropOrder(ids, 3, 4), ids); // back where it was
  assert.deepEqual(dropOrder(ids, 3, 99), [1, 2, 4, 5, 3]); // a row that has gone: the end
  assert.deepEqual(ids, [1, 2, 3, 4, 5]); // the input is left alone
});

test("the drop target is the first row whose middle is below the pointer", () => {
  const rows = [{ id: 7, top: 0, bottom: 100 }, { id: 8, top: 110, bottom: 210 }, { id: 9, top: 220, bottom: 320 }];
  assert.equal(dropBefore(rows, -40), 7);
  assert.equal(dropBefore(rows, 49), 7);
  assert.equal(dropBefore(rows, 51), 8);
  assert.equal(dropBefore(rows, 200), 9);
  assert.equal(dropBefore(rows, 271), null);
  assert.equal(dropBefore([], 10), null);
});

test("the drag handle follows the arrows: editors, manual order, open items only", () => {
  as("editor");
  const html = itemHTML(item({ id: 4 }), true);
  assert.ok(html.includes('class="handle" data-id="4"'));
  assert.ok(html.includes('aria-hidden="true"')); // the arrows are the accessible way to move
  assert.ok(html.includes('data-act="up"') && html.includes('data-act="down"'));
  assert.ok(!itemHTML(item(), false).includes('class="handle"'));
  assert.ok(!itemHTML(item({ purchased: true, purchased_by: "G", purchased_at: 1 }), true).includes('class="handle"'));
  as("shopper");
  assert.ok(!itemHTML(item(), true).includes('class="handle"'));
  as("editor", true); // an editor on their own tab can still reorder it
  assert.ok(itemHTML(item(), true).includes('class="handle"'));
});

test("a drop sends every id on the tab, bought and pending-delete ones in their slots, then refreshes", async () => {
  fresh();
  as("editor");
  const rows = [item({ id: 1, name: "A", position: 0 }), item({ id: 2, name: "B", position: 1 }),
                item({ id: 3, name: "C", position: 2, purchased: true, purchased_by: "G", purchased_at: 1 }),
                item({ id: 4, name: "D", position: 3 })];
  const requests = [];
  ctx.fetch = async (path, init) => {
    requests.push([`${init.method} ${path}`, init.body && JSON.parse(init.body)]);
    if (path === "/api/people") return reply(200, [{ id: 1, name: "Alex", count: rows.length }]);
    if (path === "/api/people/1/items") return reply(200, { person: { id: 1, name: "Alex" }, items: rows });
    return reply(200, { ok: true });
  };
  state.current = 1; state.view = "list";
  await selectPerson(1);
  assert.deepEqual([...state.ids], [1, 2, 3, 4]);
  deleteWithUndo(rows[1]); // B waits out its undo window: gone from the screen, still on the server
  assert.equal(names(state.items), "ACD");
  requests.length = 0;
  await dropItem(4, 1); // D dragged onto A
  assert.deepEqual(requests[0], ["PUT /api/people/1/order", { ids: [4, 1, 2, 3] }]);
  assert.deepEqual(requests.slice(1).map(r => r[0]), ["GET /api/people", "GET /api/people/1/items"]);
  assert.equal(pendingDeletes.pending(), 1); // dragging doesn't end the undo window
  undoDelete(2);
  assert.equal(pendingDeletes.pending(), 0);
});

test("a refused order is reported and the list reloads", async () => {
  fresh();
  as("editor");
  const rows = [item({ id: 1, name: "A" }), item({ id: 2, name: "B", position: 1 })];
  const requests = [];
  ctx.fetch = async (path, init) => {
    requests.push(`${init.method} ${path}`);
    if (init.method === "PUT") return reply(400, { error: "The list changed. Refresh and try again." });
    if (path === "/api/people") return reply(200, [{ id: 1, name: "Alex", count: 2 }]);
    return reply(200, { person: { id: 1, name: "Alex" }, items: rows });
  };
  state.current = 1; state.view = "list";
  await selectPerson(1);
  await dropItem(2, 1);
  assert.deepEqual(requests.slice(-3), ["PUT /api/people/1/order", "GET /api/people", "GET /api/people/1/items"]);
  assert.equal(names(state.items), "AB"); // the server's order again
});

// LAN visitors: which tab is yours?
const { needsLanPick, lanWhoLabel, lanPickerHTML } = vm.runInContext("({ needsLanPick, lanWhoLabel, lanPickerHTML })", ctx);
const lanMe = (over = {}) => ({ source: "lan", email: null, role: "editor", lan_tab: null, lan_tab_chosen: false, ...over });
const tabs = [{ id: 1, name: "Alex", color: "#1f4d3a" }, { id: 2, name: `<img src=x onerror="alert(1)">`, color: null }];

test("only a LAN visitor who hasn't chosen yet is asked, and only when there are tabs", () => {
  assert.equal(needsLanPick(lanMe(), tabs), true);
  assert.equal(needsLanPick(lanMe({ lan_tab_chosen: true }), tabs), false);
  assert.equal(needsLanPick(lanMe(), []), false);
  assert.equal(needsLanPick({ source: "cloudflare", email: "tester@example.com" }, tabs), false);
  assert.equal(needsLanPick(null, tabs), false);
});

test("the header names the picked tab, or says just looking", () => {
  assert.equal(lanWhoLabel(lanMe({ lan_tab: 1, lan_tab_chosen: true }), tabs), "You: Alex");
  assert.equal(lanWhoLabel(lanMe({ lan_tab_chosen: true }), tabs), "Just looking");
  assert.equal(lanWhoLabel(lanMe(), tabs), "Which list is yours?");
  assert.equal(lanWhoLabel(lanMe({ lan_tab: 9, lan_tab_chosen: true }), tabs), "Just looking");
});

test("the picker escapes tab names and marks the current choice", () => {
  const html = lanPickerHTML(tabs, lanMe({ lan_tab: 1, lan_tab_chosen: true }));
  assert.ok(!html.includes("<img"));
  assert.ok(html.includes("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"));
  assert.match(html, /data-pick="1"\s+aria-pressed="true"/);
  assert.match(html, /data-pick="2"\s+aria-pressed="false"/);
  assert.match(html, /data-pick=""\s+aria-pressed="false"[^>]*>\s*Just looking/);
  assert.match(lanPickerHTML(tabs, lanMe({ lan_tab_chosen: true })), /data-pick=""\s+aria-pressed="true"/);
  assert.match(lanPickerHTML(tabs, lanMe()), /data-pick=""\s+aria-pressed="false"/);
});

// ------------------------------------------------------------ quantities ("wants N")
const { toSpend, unitsFree, quantityOf } = vm.runInContext("({ toSpend, unitsFree, quantityOf })", ctx);
const claim = (over = {}) => ({ id: 7, kind: "purchase", by: "Grandma", count: 2, at: 1700000000, mine: false, ...over });
const mugs = (over = {}) => item({ name: "Mug", quantity: 4, bought_count: 0, reserved_count: 0, claims: [], ...over });

test("an item that wants several says so, to everyone including its owner", () => {
  as("shopper");
  assert.ok(itemHTML(mugs(), false).includes("Wants 4"));
  assert.ok(!itemHTML(item(), false).includes("Wants"));
  as("editor", true);
  assert.ok(itemHTML(mugs(), false).includes("Wants 4"));
});

test("shoppers see progress and who has how many, escaped", () => {
  as("shopper");
  const evil = "<img src=x onerror=alert(1)>";
  const html = itemHTML(mugs({ bought_count: 2, reserved_count: 1, purchased_by: evil,
    claims: [claim({ by: evil }), claim({ id: 8, kind: "reserve", by: "Uncle", count: 1 })] }), false);
  assert.ok(html.includes("2 of 4 bought · 1 reserved"));
  assert.ok(html.includes("Got by &lt;img src=x onerror=alert(1)&gt; ×2") && html.includes("Reserved by Uncle ×1"));
  assert.ok(!/<img src=x/.test(html));
  // one unit is still free: anyone can buy or reserve it; undo is not theirs to offer
  assert.deepEqual(acts(html), ["buy", "reserve"]);
});

test("undo and release are offered per claim to its owner or an editor, with its id", () => {
  const full = mugs({ bought_count: 3, reserved_count: 1, claims: [claim({ count: 3 }), claim({ id: 8, kind: "reserve", count: 1, mine: true })] });
  as("shopper");
  const html = itemHTML(full, false);
  assert.deepEqual(acts(html), ["release", "buy"]); // nothing free, but your own reservation is yours to buy
  assert.ok(html.includes('data-act="release" data-id="1" data-claim="8"'));
  as("editor");
  assert.deepEqual(acts(itemHTML(full, false)), ["unbuy", "release", "buy", "edit", "del"]);
});

test("a fully bought item can be archived; an owner-removed one takes no new claims", () => {
  as("editor");
  const done = mugs({ bought_count: 4, purchased: true, claims: [claim({ count: 4 })] });
  assert.deepEqual(acts(itemHTML(done, false)), ["unbuy", "archive", "edit", "del"]);
  as("shopper");
  const removed = mugs({ removed_by_owner: true, bought_count: 1, claims: [claim({ count: 1 })] });
  assert.equal(unitsFree(removed), 0);
  assert.deepEqual(acts(itemHTML(removed, false)), []);
  assert.ok(itemHTML(removed, false).includes("Removed from list after purchase"));
});

test("an item lowered to one keeps its claims on view", () => {
  as("shopper");
  const html = itemHTML(item({ quantity: 1, bought_count: 2, purchased: true, claims: [claim()] }), false);
  assert.ok(html.includes("2 of 1 bought") && html.includes("Got by Grandma ×2") && !html.includes("Wants"));
});

test("the owner's own tab shows no progress toward the quantity", () => {
  as("editor", true);
  // the server sends no claims to the owner; even if some slipped through, nothing is shown
  const html = itemHTML(mugs({ bought_count: 2, claims: [claim()] }), false);
  for (const leak of ["of 4 bought", "Got by", "Grandma", 'data-act="buy"', 'data-act="unbuy"']) assert.ok(!html.includes(leak), leak);
});

test("what is left to spend counts the units still to buy", () => {
  assert.equal(toSpend([mugs({ price: 5, bought_count: 1 }), item({ price: 10 }), item({ price: 3, purchased: true }),
                        mugs({ price: 2, bought_count: 4, purchased: true })]), 25);
  assert.equal(unitsFree(mugs({ bought_count: 1, reserved_count: 2 })), 1);
  assert.equal(unitsFree(mugs({ quantity: 2, bought_count: 1, reserved_count: 2 })), 0);
});

test("a blank How many means one; anything else goes to the server to judge", () => {
  assert.equal(quantityOf(""), 1);
  assert.equal(quantityOf("  "), 1);
  assert.equal(quantityOf("4"), 4);
  assert.ok(Number.isNaN(quantityOf("abc")));
});
