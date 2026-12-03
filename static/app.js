"use strict";

const $ = (s, el = document) => el.querySelector(s);
const state = { me: null, people: [], current: null, items: [], person: null, editing: null, buying: null,
  photo: { blob: null, remove: false, previewUrl: null }, link: { url: null, ticket: 0, found: null },
  loadedAt: 0, refreshing: false,
  ids: [], // every item id the server last sent for this tab, in its order, pending deletes included
  view: "list", occasion: "" };

const ICON = {
  link: '<svg viewBox="0 0 24 24"><path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
  store: '<svg viewBox="0 0 24 24"><path d="M4 9l1.5-5h13L20 9M4 9v11h16V9M4 9h16M9 20v-6h6v6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>',
  check: '<svg viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  grip: '<svg viewBox="0 0 24 24"><g fill="currentColor"><circle cx="9" cy="6" r="1.6"/><circle cx="15" cy="6" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="9" cy="18" r="1.6"/><circle cx="15" cy="18" r="1.6"/></g></svg>',
};

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
const money = n => n == null ? "" : "$" + Number(n).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const host = u => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; } };
const day = t => new Date(t * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch { /* storage unavailable */ } },
};

const session = {
  get(k) { try { return sessionStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { sessionStorage.setItem(k, v); return true; } catch { return false; } },
  del(k) { try { sessionStorage.removeItem(k); } catch { /* storage unavailable */ } },
};

// The server never redirects API calls, so a redirect is Cloudflare Access sending an expired
// session to its login page. 401s and the server's own "sign-in required" 403 mean the same.
// A plain network error is not one of these: offline, a reload would only lose the list.
const isAuthFailure = err => err.status === 0 || err.status === 401 ||
  (err.status === 403 && /sign-in required/i.test(err.message));

// Reload once so Access can show its login. The flag stops a loop when signing in doesn't
// help; the next request that succeeds clears it.
const RELOAD_FLAG = "wl.authReload";
function reloadToSignIn() {
  if (session.get(RELOAD_FLAG) || !session.set(RELOAD_FLAG, "1")) return false;
  location.reload();
  return true;
}

async function send(path, init, what = "Request") {
  // Following Access's redirect fails as an opaque "Failed to fetch"; stopping at it lets us tell.
  const r = await fetch(path, { ...init, credentials: "same-origin", redirect: "manual" });
  let data = null;
  try { data = await r.json(); } catch { /* non-JSON */ }
  if (r.ok) { session.del(RELOAD_FLAG); return data; }
  const err = new Error(r.type === "opaqueredirect" ? "Your sign-in has expired. Reload the page to sign in again."
    : (data && data.error) || `${what} failed (${r.status})`);
  err.status = r.status;
  if (isAuthFailure(err) && reloadToSignIn()) return new Promise(() => {}); // the page is going away
  throw err;
}

function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: { "X-Wishlist": "1" } };
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  // keepalive lets a request outlive the page, for what must still be sent when the tab is hidden or closed.
  if (opts.keepalive) init.keepalive = true;
  return send(path, init);
}

// A plain toast shows a message briefly. With an action ({ label, run, key }) it also shows a
// button, and stays up as long as an undo window lasts.
const UNDO_MS = 5000;
function hideToast() {
  const t = $("#toast");
  clearTimeout(toast._t); toast.key = null;
  t.hidden = true;
}
function toast(msg, action) {
  const t = $("#toast"), btn = $("#toastAction");
  $("#toastMsg").textContent = msg;
  toast.key = action ? action.key : null;
  btn.hidden = !action;
  btn.onclick = null;
  if (action) {
    btn.textContent = action.label;
    btn.onclick = () => { hideToast(); action.run(); };
  }
  t.hidden = false;
  if (action) btn.focus(); // the item's own buttons are gone, so keyboard users land on Undo
  clearTimeout(toast._t); toast._t = setTimeout(hideToast, action ? UNDO_MS : 2600);
}

// Deleting waits UNDO_MS before it is sent, so Undo can cancel it. Timers and sending are injected
// so the timing logic can be tested. A pending or in-flight item stays hidden from every render.
function createPendingDeletes({ send, onSent, onSettled, delay = UNDO_MS,
                                setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = h => clearTimeout(h) }) {
  const waiting = new Map(); // id -> { item, timer }: still undoable
  const sending = new Set(); // ids whose DELETE is on its way
  function commit(id, keepalive) {
    const w = waiting.get(id);
    if (!w) return Promise.resolve();
    clearTimer(w.timer);
    waiting.delete(id);
    sending.add(id);
    if (onSent) onSent(id);
    let p;
    try { p = Promise.resolve(send(w.item, keepalive)); } catch (err) { p = Promise.reject(err); }
    return p.then(() => null, err => err).then(err => { sending.delete(id); if (onSettled) return onSettled(w.item, err); });
  }
  return {
    // One toast, one undo: a new delete sends the one before it right away.
    start(item) {
      this.flush();
      waiting.set(item.id, { item, timer: setTimer(() => commit(item.id, false), delay) });
    },
    // Returns the item that was put back, or null when it was already sent.
    undo(id) {
      const w = waiting.get(id);
      if (!w) return null;
      clearTimer(w.timer);
      waiting.delete(id);
      return w.item;
    },
    flush(keepalive = false) { return Promise.all([...waiting.keys()].map(id => commit(id, keepalive))); },
    hide: items => items.filter(i => !waiting.has(i.id) && !sending.has(i.id)),
    pending: () => waiting.size,
  };
}

const pendingDeletes = createPendingDeletes({
  send: (item, keepalive) => api(`/api/items/${item.id}`, { method: "DELETE", body: {}, keepalive }),
  onSent: id => { if (toast.key === id) hideToast(); }, // too late to undo
  onSettled: async (item, err) => {
    if (err) toast(err.message);
    await refresh().catch(() => {}); // an item that failed to delete reappears
  },
});

function deleteWithUndo(item) {
  pendingDeletes.start(item);
  state.items = state.items.filter(i => i.id !== item.id);
  renderItems();
  toast(`Deleted \u201c${item.name}\u201d`, { label: "Undo", key: item.id, run: () => undoDelete(item.id) });
}

function undoDelete(id) {
  const item = pendingDeletes.undo(id);
  if (!item) return;
  // On another tab, or the other of List and History, the next load brings it back.
  if (state.person && state.person.id === item.person_id && !!item.archived_at === (state.view === "history")
      && !state.items.some(i => i.id === id)) {
    state.items = [...state.items, item];
    renderItems();
  }
}

const isEditor = () => state.me && state.me.role === "editor";
const canEdit = i => isEditor() || i.my_idea;
// Signed-in people can leave secret ideas on someone else's tab. LAN users have no identity,
// so they could be looking at their own tab: the server refuses them.
const canAddIdea = p => !!(state.me && state.me.email && p && !p.is_me);

// ------------------------------------------------------------ per-person colors
const DEFAULT_COLOR = "#1f4d3a";
const colorOf = p => (p && p.color) || DEFAULT_COLOR;
function inkFor(hex) {
  const [r, g, b] = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  const L = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  // pick whichever text color has more contrast
  return (L + 0.05) / 0.05 > 1.05 / (L + 0.05) ? "#1d2420" : "#ffffff";
}
function applyAccent(person) {
  const root = document.documentElement.style;
  if (person && person.color) {
    root.setProperty("--accent", person.color);
    root.setProperty("--accent-ink", inkFor(person.color));
  } else {
    root.removeProperty("--accent");
    root.removeProperty("--accent-ink");
  }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = colorOf(person);
}

// ------------------------------------------------------------ loading
async function boot() {
  try {
    state.me = await api("/api/me");
  } catch (e) {
    document.body.innerHTML = `<p class="empty">${esc(e.message)}</p>`;
    return;
  }
  $("#me").textContent = `${state.me.name} · ${isEditor() ? "can edit" : "can check off"}`;
  $("#settingsBtn").hidden = !isEditor();
  $("#logout").hidden = state.me.source !== "cloudflare";
  $("#sort").value = store.get("wl.sort") || "manual";
  $("#showBought").checked = store.get("wl.showBought") !== "0";
  await loadPeople();
  // Ask a new LAN visitor which tab is theirs before any list is shown.
  if (needsLanPick(state.me, state.people) && await openLanPicker(true)) await loadPeople();
  renderLanWho();
  const saved = Number(store.get("wl.tab"));
  const first = state.people.find(p => p.id === saved) || state.people[0];
  if (first) await selectPerson(first.id); else renderItems();
}

// ------------------------------------------------------------ LAN visitors: which tab is yours?
// LAN visitors have no sign-in, so they say which tab is theirs and the server hides its gift state
// from them, as for a signed-in owner. Not a sign-in: it only spares an honest visitor's surprises.
const needsLanPick = (me, people) => !!(me && me.source === "lan" && !me.lan_tab_chosen && people.length);

function lanWhoLabel(me, people) {
  const p = me.lan_tab != null && people.find(x => x.id === me.lan_tab);
  return p ? `You: ${p.name}` : me.lan_tab_chosen ? "Just looking" : "Which list is yours?";
}

function renderLanWho() {
  const b = $("#lanWhoBtn");
  b.hidden = state.me.source !== "lan";
  b.textContent = lanWhoLabel(state.me, state.people);
}

function lanPickerHTML(people, me) {
  const pick = (id, label, dot) => `<li><button type="button" class="btn lan-pick" data-pick="${id}"
    aria-pressed="${me.lan_tab_chosen && me.lan_tab === (id === "" ? null : id)}"${dot ? ` style="--dot:${dot}"` : ""}>
    ${dot ? '<span class="dot"></span>' : ""}${esc(label)}</button></li>`;
  return people.map(p => pick(p.id, p.name, colorOf(p))).join("") + pick("", "Just looking", null);
}

// Resolves true once the visitor has chosen. The first time there is no Cancel; closing it anyway
// leaves the choice unmade, and the next visit asks again.
function openLanPicker(first = false) {
  const dlg = $("#lanDlg");
  $("#lanList").innerHTML = lanPickerHTML(state.people, state.me);
  $("#lanErr").textContent = "";
  $("#lanActions").hidden = first;
  dlg.returnValue = "";
  dlg.showModal();
  return new Promise(resolve => dlg.addEventListener("close", () => resolve(dlg.returnValue === "picked"), { once: true }));
}

async function onLanPick(e) {
  const b = e.target.closest("button[data-pick]");
  if (!b) return;
  try {
    state.me = await api("/api/lan-tab", { method: "POST", body: { person_id: b.dataset.pick ? Number(b.dataset.pick) : null } });
    $("#lanDlg").close("picked");
  } catch (err) { $("#lanErr").textContent = err.message; }
}

async function loadPeople() {
  state.people = await api("/api/people");
  state.loadedAt = Date.now();
  renderTabs();
}

async function selectPerson(id) {
  state.current = id;
  store.set("wl.tab", String(id));
  renderTabs();
  const view = state.view;
  const data = await api(`/api/people/${id}/${view === "history" ? "history" : "items"}`);
  if (state.current !== id || state.view !== view) return; // the user moved on while this loaded
  state.person = data.person;
  state.ids = data.items.map(i => i.id);
  state.items = pendingDeletes.hide(data.items);
  renderItems();
}

async function refresh() {
  await loadPeople();
  if (state.current && state.people.some(p => p.id === state.current)) await selectPerson(state.current);
  else if (state.people[0]) await selectPerson(state.people[0].id);
  else { state.person = null; state.items = []; state.ids = []; renderItems(); }
}

// Installed on a phone, the app sits open for days. Catch up when it comes back to the front.
const REFRESH_AFTER_MS = 30_000;
const shouldRefresh = ({ visible, dialogOpen, busy, loadedAt, now }) =>
  visible && !dialogOpen && !busy && loadedAt > 0 && now - loadedAt > REFRESH_AFTER_MS;

async function backgroundRefresh() {
  state.refreshing = true;
  try { await refresh(); } catch { /* quietly keep what is on screen */ }
  finally { state.refreshing = false; }
}

// ------------------------------------------------------------ rendering
function renderTabs() {
  const nav = $("#tabs");
  nav.innerHTML = state.people.map(p => `
    <button class="tab" role="tab" data-id="${p.id}" aria-selected="${p.id === state.current}" style="--dot:${colorOf(p)}">
      <span class="dot"></span>${esc(p.name)}<span class="count">${p.count}</span>
    </button>`).join("");
  applyAccent(state.people.find(p => p.id === state.current));
  const sel = nav.querySelector('[aria-selected="true"]');
  if (sel) sel.scrollIntoView({ block: "nearest", inline: "nearest" });
}

const SORTS = {
  manual: (a, b) => a.position - b.position || a.id - b.id,
  priority: (a, b) => a.priority - b.priority || a.position - b.position,
  "price-asc": (a, b) => (a.price ?? Infinity) - (b.price ?? Infinity),
  "price-desc": (a, b) => (b.price ?? -Infinity) - (a.price ?? -Infinity),
  name: (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }),
  newest: (a, b) => b.created_at - a.created_at,
  where: (a, b) => (a.kind === b.kind ? 0 : a.kind === "online" ? -1 : 1) ||
                   (a.store || host(a.url)).localeCompare(b.store || host(b.url)),
};

const occasionsIn = items => [...new Set(items.map(i => i.occasion).filter(Boolean))]
  .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: "base" }));

// No sortKey keeps the server's order (History comes newest first).
function visibleItems(items, { sortKey, showBought = true, occasion = "" }) {
  let out = sortKey ? [...items].sort(SORTS[sortKey] || SORTS.manual) : [...items];
  out.sort((a, b) => a.purchased - b.purchased); // stable: purchased sink to bottom
  if (!showBought) out = out.filter(i => !i.purchased);
  if (occasion) out = out.filter(i => i.occasion === occasion);
  return out;
}

// The sizes and preferences note: escaped, line breaks kept by CSS (white-space: pre-wrap).
// Returns "" when there is nothing to show, so the caller can hide the box.
function aboutHTML(about) {
  const t = String(about ?? "").trim();
  return t ? `<b>Sizes and preferences</b>${esc(t)}` : "";
}

function renderItems() {
  endDrag(false); // the rows it was moving are about to be replaced
  const ul = $("#items"), empty = $("#empty");
  const p = state.person;
  const history = state.view === "history";
  const about = history || !p ? "" : aboutHTML((state.people.find(x => x.id === p.id) || {}).about);
  $("#aboutNote").innerHTML = about;
  $("#aboutNote").hidden = !about;
  $("#ownerNote").hidden = !(p && p.is_me) || history;
  $("#historyBtn").hidden = !p;
  $("#historyBtn").textContent = history ? "Back to list" : "History";
  $("#sort").hidden = $("#showBoughtLabel").hidden = history;
  $("#addBtn").hidden = history || !(isEditor() || canAddIdea(p));
  $("#addLabel").textContent = isEditor() ? "Add item" : "Add idea";

  if (!p) {
    ul.innerHTML = "";
    $("#summary").textContent = "";
    empty.hidden = false;
    empty.textContent = isEditor() ? "No lists yet. Open Settings to add a person." : "No lists yet.";
    return;
  }

  const occasions = occasionsIn(state.items);
  if (!occasions.includes(state.occasion)) state.occasion = "";
  const filter = $("#occasion");
  filter.hidden = !occasions.length;
  filter.innerHTML = '<option value="">All occasions</option>' + occasions.map(o =>
    `<option value="${esc(o)}"${o === state.occasion ? " selected" : ""}>${esc(o)}</option>`).join("");

  const sortKey = $("#sort").value;
  const items = history ? visibleItems(state.items, { occasion: state.occasion })
    : visibleItems(state.items, { sortKey, showBought: $("#showBought").checked, occasion: state.occasion });

  const total = state.items.length;
  const bought = state.items.filter(i => i.purchased).length;
  const reserved = state.items.filter(i => !i.purchased && i.reserved_by).length;
  const remaining = toSpend(state.items);
  $("#summary").innerHTML = history ? `<b>${total}</b> gift${total === 1 ? "" : "s"} given`
    : p.is_me ? `<b>${total}</b> item${total === 1 ? "" : "s"} on your list`
    : `<b>${total - bought}</b> still wanted${reserved ? ` · <b>${reserved}</b> reserved` : ""} · ` +
      `<b>${bought}</b> purchased${remaining ? ` · ${money(remaining)} to go` : ""}`;
  $("#archiveAllBtn").hidden = history || !isEditor() || p.is_me || !bought;

  // Moving swaps with the next item on the server, which a filter could be hiding.
  const canMove = !history && isEditor() && sortKey === "manual" && !state.occasion;
  ul.innerHTML = items.map(i => itemHTML(i, canMove)).join("");

  empty.hidden = items.length > 0;
  if (!items.length) {
    empty.textContent = history
      ? (p.is_me ? "Gifts you've been given show up here once they're archived." : `Nothing archived for ${p.name} yet.`)
      : total ? "Everything on this list has been purchased."
      : isEditor() ? `Nothing on ${p.name}'s list yet. Tap “Add item”.`
      : canAddIdea(p) ? `Nothing on ${p.name}'s list yet. Tap “Add idea” to suggest something only others can see.`
      : `Nothing on ${p.name}'s list yet.`;
  }
}

// Quantities: an item that wants several (or did when it was claimed) records purchases and reservations
// per buyer, each for some units, in i.claims. The owner's own tab gets the quantity but never claims.
const countsUnits = i => (i.quantity || 1) > 1 || (i.claims || []).length > 0;
const myClaim = (i, kind) => (i.claims || []).find(c => c.kind === kind && c.mine) || null;
// Units still free to buy or reserve; an item the owner took off the list takes no new claims.
const unitsFree = i => i.removed_by_owner ? 0
  : Math.max(0, (i.quantity || 1) - (i.bought_count || 0) - (i.reserved_count || 0));
// What is left to spend on a tab: the price of every unit not yet bought.
const toSpend = items => items.filter(i => !i.purchased)
  .reduce((s, i) => s + (i.price || 0) * Math.max(0, (i.quantity || 1) - (i.bought_count || 0)), 0);

function claimsHTML(i) {
  const q = i.quantity || 1, held = i.reserved_count || 0;
  const rows = (i.claims || []).map(c => {
    const buy = c.kind === "purchase";
    const undo = c.mine || isEditor()
      ? `<button class="btn small" data-act="${buy ? "unbuy" : "release"}" data-id="${i.id}" data-claim="${Number(c.id)}">${buy ? "Undo" : "Release"}</button>`
      : "";
    return `<div class="got${buy ? "" : " reserved"}">${buy ? ICON.check + "Got" : "Reserved"} by ${esc(c.by)} ×${Number(c.count)} · ${day(c.at)} ${undo}</div>`;
  });
  return `<div class="got">${Number(i.bought_count || 0)} of ${Number(q)} bought${held ? ` · ${Number(held)} reserved` : ""}</div>` +
    rows.join("");
}

function itemHTML(i, canMove) {
  const p = state.person;
  const name = i.kind === "online" && i.url
    ? `<a href="${esc(i.url)}" target="_blank" rel="noopener noreferrer">${esc(i.name)}</a>`
    : esc(i.name);
  const where = i.kind === "online"
    ? `<span class="where">${ICON.link}${esc(host(i.url) || "Online")}</span>`
    : `<span class="where">${ICON.store}${esc(i.store || "In store")}</span>`;
  const stars = `<span class="stars" title="Priority">${"★".repeat(4 - i.priority)}</span>`;
  const tags = ((i.quantity || 1) > 1 ? `<span class="tag">Wants ${Number(i.quantity)}</span>` : "") +
    (i.occasion ? `<span class="tag">${esc(i.occasion)}</span>` : "") +
    (i.secret ? `<span class="idea">Secret idea from ${esc(i.created_by || "someone")}</span>` : "") +
    (i.removed_by_owner ? `<span class="removed">Removed from list after ${i.purchased || i.bought_count ? "purchase" : "it was reserved"}</span>` : "");

  const btn = (act, label, cls = "btn small") => `<button class="${cls}" data-act="${act}" data-id="${i.id}">${label}</button>`;
  const acts = [];
  let got = "";
  if (i.archived_at) {
    // Archiving ends the surprise, so the giver shows on the owner's own tab too.
    got = `<div class="got">${ICON.check}Given by ${esc(i.purchased_by)} · ${day(i.purchased_at)}</div>`;
    if (isEditor() && !p.is_me) acts.push(btn("restore", "Restore"));
  } else if (!p.is_me && countsUnits(i)) {
    got = claimsHTML(i);
    const free = unitsFree(i);
    if (free || myClaim(i, "reserve")) acts.push(btn("buy", "Mark purchased", "btn buy"));
    if (free) acts.push(btn("reserve", "Reserve"));
    if (i.purchased && isEditor()) acts.push(btn("archive", "Archive"));
  } else if (!p.is_me) {
    if (i.purchased) {
      got = `<div class="got">${ICON.check}Got by ${esc(i.purchased_by)} · ${day(i.purchased_at)}</div>`;
      if (i.mine || isEditor()) acts.push(btn("unbuy", "Undo purchase"));
      if (isEditor()) acts.push(btn("archive", "Archive"));
    } else if (i.reserved_by) {
      got = `<div class="got reserved">Reserved by ${esc(i.reserved_by)} · ${day(i.reserved_at)}</div>`;
      if (i.reserved_mine) acts.push(btn("buy", "Mark purchased", "btn buy"));
      if (i.reserved_mine || isEditor()) acts.push(btn("release", "Release"));
    } else {
      acts.push(btn("buy", "Mark purchased", "btn buy"), btn("reserve", "Reserve"));
    }
  }
  acts.push('<span class="spacer"></span>');
  if (isEditor() && canMove && !i.purchased) {
    // Dragging is for pointers and touch; the arrows stay for keyboards and screen readers.
    acts.push(`<span class="handle" data-id="${i.id}" title="Drag to reorder" aria-hidden="true">${ICON.grip}</span>`);
    acts.push(`<button class="btn small" data-act="up" data-id="${i.id}" aria-label="Move up">↑</button>`);
    acts.push(`<button class="btn small" data-act="down" data-id="${i.id}" aria-label="Move down">↓</button>`);
  }
  if (canEdit(i)) {
    if (!i.archived_at) acts.push(btn("edit", "Edit"));
    acts.push(btn("del", "Delete", "btn small danger"));
  }

  const thumb = i.thumb_url
    ? `<button class="thumb" data-act="photo" data-id="${i.id}" aria-label="View photo of ${esc(i.name)}"><img src="${esc(i.thumb_url)}" alt="" loading="lazy"></button>`
    : "";

  return `<li class="item${i.purchased ? " bought" : ""}${i.secret ? " secret" : ""}${thumb ? " has-photo" : ""}">
    ${thumb}
    <div class="name">${name}</div>
    <div class="price${i.price == null ? " none" : ""}">${i.price == null ? "no price" : money(i.price)}</div>
    <div class="meta">${where}${stars}${tags}</div>
    ${i.notes ? `<p class="notes">${esc(i.notes)}</p>` : ""}
    ${got}
    <div class="item-actions">${acts.join("")}</div>
  </li>`;
}

// ------------------------------------------------------------ item dialog
function setKind(form, kind) {
  form.classList.toggle("kind-online", kind === "online");
  form.classList.toggle("kind-store", kind === "store");
}

function openItemDialog(item) {
  const f = $("#itemForm");
  f.reset();
  $("#itemErr").textContent = "";
  state.editing = item || null;
  const name = state.person.name;
  $("#itemDlgTitle").textContent = item ? "Edit item" : isEditor() ? `Add to ${name}'s list` : `Gift idea for ${name}`;
  // New items only. Shoppers can only add secret ideas, so it's always ticked for them.
  $("#secretRow").hidden = !!item || !canAddIdea(state.person);
  $("#secretWho").textContent = name;
  f.secret.checked = f.secret.disabled = !isEditor();
  const kind = item ? item.kind : (store.get("wl.kind") || "online");
  f.kind.value = kind;
  setKind(f, kind);
  if (item) {
    f.name.value = item.name;
    f.url.value = item.url || "";
    f.store.value = item.store || "";
    f.price.value = item.price ?? "";
    f.priority.value = String(item.priority);
    f.quantity.value = item.quantity > 1 ? String(item.quantity) : "";
    f.notes.value = item.notes || "";
  }
  f.occasion.value = item ? item.occasion || "" : state.occasion;
  // Editors can move an item filed on the wrong tab, but never off their own (the server refuses).
  const movable = !!item && isEditor() && !state.person.is_me && !item.archived_at && !item.removed_by_owner
    && state.people.length > 1;
  $("#tabRow").hidden = !movable;
  f.person.innerHTML = movable ? state.people.map(p =>
    `<option value="${Number(p.id)}"${p.id === state.person.id ? " selected" : ""}>${esc(p.name)}</option>`).join("") : "";
  resetPhoto(item && item.thumb_url);
  resetLink(item && item.url);
  // Suggest stores already used on any visible list
  const stores = [...new Set(state.items.map(i => i.store).filter(Boolean))];
  $("#storeList").innerHTML = stores.map(s => `<option value="${esc(s)}">`).join("");
  api("/api/occasions").then(list => {
    $("#occasionList").innerHTML = list.map(o => `<option value="${esc(o)}">`).join("");
  }).catch(() => { /* suggestions are optional */ });
  $("#itemDlg").showModal();
  f.name.focus();
}

// The "How many" field: blank means one; anything that isn't a whole number goes to the server as is
// (null for junk), which answers with the reason.
const quantityOf = v => String(v ?? "").trim() === "" ? 1 : Number(v);

async function saveItem(e) {
  e.preventDefault();
  const f = e.target;
  const kind = f.kind.value;
  const body = {
    name: f.name.value, kind,
    url: kind === "online" ? f.url.value : "",
    store: kind === "store" ? f.store.value : "",
    price: f.price.value, priority: f.priority.value, notes: f.notes.value, occasion: f.occasion.value,
    quantity: quantityOf(f.quantity.value),
  };
  const secret = !state.editing && !$("#secretRow").hidden && f.secret.checked;
  const from = state.person.id;
  const dest = state.editing && !$("#tabRow").hidden ? Number(f.person.value) : from;
  const submit = f.querySelector('button[type="submit"]');
  submit.disabled = true;
  try {
    const saved = state.editing
      ? await api(`/api/items/${state.editing.id}`, { method: "PATCH", body })
      : await api(`/api/people/${state.person.id}/${secret ? "ideas" : "items"}`, { method: "POST", body });
    try {
      if (state.photo.blob) {
        $("#photoHint").textContent = "Uploading photo…";
        await uploadPhoto(saved.id, state.photo.blob);
      } else if (state.photo.remove) {
        await api(`/api/items/${saved.id}/photo`, { method: "DELETE", body: {} });
      }
    } catch (err) {
      // The item itself saved; keep the dialog open on the edit view so the photo can be retried.
      state.editing = saved;
      $("#itemDlgTitle").textContent = "Edit item";
      $("#photoHint").textContent = "";
      $("#itemErr").textContent = `Item saved, but the photo didn't upload: ${err.message}`;
      await refresh();
      return;
    }
    let moved = null;
    if (dest !== from) {
      try {
        await api(`/api/items/${saved.id}/transfer`, { method: "POST", body: { person_id: dest } });
        moved = state.people.find(p => p.id === dest);
      } catch (err) {
        state.editing = saved;
        $("#itemErr").textContent = `Item saved, but it didn't move: ${err.message}`;
        await refresh();
        return;
      }
    }
    store.set("wl.kind", kind);
    $("#itemDlg").close();
    toast(moved ? `Moved to ${moved.name}` : state.editing ? "Saved" : "Added");
    await refresh();
  } catch (err) { $("#itemErr").textContent = err.message; }
  finally { submit.disabled = false; }
}

// ------------------------------------------------------------ fill in from a link
// What a link preview can fill in: only fields that are still empty, never what the user typed.
function linkFill(found, form) {
  const fill = {};
  if (!found) return fill;
  if (found.title && !form.name.trim()) fill.name = found.title;
  if (found.price != null && !String(form.price).trim()) fill.price = Number(found.price).toFixed(2);
  if (found.image && !form.hasPhoto) fill.image = found.image;
  return fill;
}

function linkOfferLabel(fill) {
  const parts = [fill.name && "name", fill.price && "price", fill.image && "photo"].filter(Boolean);
  if (!parts.length) return "";
  const list = parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}`;
  return `Fill in ${list} from the page`;
}

// The server sends the photo as a data: URL; the CSP keeps fetch() away from those, so decode it here.
function dataUrlBlob(url) {
  const m = /^data:([\w/+.-]+);base64,([A-Za-z0-9+/=]*)$/.exec(url || "");
  if (!m) return null;
  const bin = atob(m[2]);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return new Blob([bytes], { type: m[1] });
}

function formFields(f) {
  return { name: f.name.value, price: f.price.value, hasPhoto: !!state.photo.previewUrl };
}

function resetLink(existingUrl) {
  state.link = { url: existingUrl || null, ticket: state.link.ticket + 1, found: null };
  $("#linkOffer").hidden = true;
}

function renderLinkOffer() {
  const label = linkOfferLabel(linkFill(state.link.found, formFields($("#itemForm"))));
  $("#linkFill").textContent = label;
  $("#linkFill").hidden = !label;
  $("#linkStatus").textContent = "";
  $("#linkOffer").hidden = !label;
}

// After a link is pasted, ask the server what the page says. Failing is normal (many shops
// block it), so errors just leave the form as it is.
async function lookUpLink() {
  const f = $("#itemForm");
  const url = f.url.value.trim();
  if (!isEditor() || f.kind.value !== "online" || !url || url === state.link.url) return;
  const ticket = ++state.link.ticket;
  state.link.url = url;
  state.link.found = null;
  $("#linkFill").hidden = true;
  $("#linkStatus").textContent = "Looking at the page…";
  $("#linkOffer").hidden = false;
  let found = null;
  try { found = await api("/api/preview", { method: "POST", body: { url } }); } catch { /* silent */ }
  if (ticket !== state.link.ticket || !$("#itemDlg").open) return; // the link or dialog moved on
  state.link.found = found;
  renderLinkOffer();
}

function fillFromLink() {
  const f = $("#itemForm");
  const fill = linkFill(state.link.found, formFields(f));
  if (fill.name) f.name.value = fill.name;
  if (fill.price) f.price.value = fill.price;
  const blob = fill.image && dataUrlBlob(fill.image);
  if (blob) {
    state.photo.blob = blob;
    state.photo.remove = false;
    setPreview(URL.createObjectURL(blob));
    $("#photoHint").textContent = "Photo from the link will be saved with the item.";
  }
  $("#linkOffer").hidden = true;
}

// ------------------------------------------------------------ item photos
const PHOTO_HINT = "Take a picture or choose one. On a computer you can also paste or drop a screenshot here.";

function setPreview(url) {
  const img = $("#photoPreview");
  if (state.photo.previewUrl && state.photo.previewUrl.startsWith("blob:")) URL.revokeObjectURL(state.photo.previewUrl);
  state.photo.previewUrl = url;
  img.hidden = !url;
  if (url) img.src = url; else img.removeAttribute("src");
  $("#photoPick").textContent = url ? "Change photo" : "Add photo";
  $("#photoRemove").hidden = !url;
  if (state.link.found) renderLinkOffer();
}

function resetPhoto(existingUrl) {
  state.photo.blob = null;
  state.photo.remove = false;
  $("#photoInput").value = "";
  $("#photoHint").textContent = PHOTO_HINT;
  setPreview(existingUrl || null);
}

// Shrink big phone photos before upload (faster over mobile data); the server re-encodes anyway.
async function shrinkImage(file, maxSide = 1600) {
  try {
    const bmp = await createImageBitmap(file, { imageOrientation: "from-image" });
    const scale = Math.min(1, maxSide / Math.max(bmp.width, bmp.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(bmp.width * scale);
    canvas.height = Math.round(bmp.height * scale);
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "#fff";                       // screenshots with transparency get a white background
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(bmp, 0, 0, canvas.width, canvas.height);
    bmp.close && bmp.close();
    const blob = await new Promise(res => canvas.toBlob(res, "image/jpeg", 0.88));
    return blob || file;
  } catch {
    return file; // browser couldn't decode it; let the server try
  }
}

async function takePhoto(file) {
  if (!file) return;
  if (!file.type.startsWith("image/")) { $("#itemErr").textContent = "That isn't an image file."; return; }
  $("#itemErr").textContent = "";
  $("#photoHint").textContent = "Preparing photo…";
  const blob = await shrinkImage(file);
  state.photo.blob = blob;
  state.photo.remove = false;
  setPreview(URL.createObjectURL(blob));
  $("#photoHint").textContent = "Photo will be saved with the item.";
}

async function uploadPhoto(itemId, blob) {
  const fd = new FormData();
  fd.append("photo", blob, "photo.jpg");
  return send(`/api/items/${itemId}/photo`, { method: "POST", headers: { "X-Wishlist": "1" }, body: fd }, "Upload");
}

function imageFrom(dataTransfer) {
  if (!dataTransfer) return null;
  for (const f of dataTransfer.files || []) if (f.type.startsWith("image/")) return f;
  for (const it of dataTransfer.items || []) {
    if (it.kind === "file" && it.type.startsWith("image/")) return it.getAsFile();
  }
  return null;
}

function openPhoto(item) {
  $("#photoBig").src = item.photo_url;
  $("#photoBig").alt = item.name;
  $("#photoCap").textContent = item.name;
  $("#photoDlg").showModal();
}

// ------------------------------------------------------------ purchase / reserve dialog
function openBuyDialog(item, mode = "buy") {
  const reserve = mode === "reserve";
  state.buying = { item, reserve };
  const f = $("#buyForm");
  f.reset();
  $("#buyErr").textContent = "";
  $("#buyTitle").textContent = reserve ? "Reserve" : "Mark as purchased";
  $("#buyLabel").textContent = reserve ? "Who's getting it?" : "Who got it?";
  $("#buySubmit").textContent = reserve ? "Reserve" : "Mark purchased";
  $("#buyWhat").textContent = `${item.name} for ${state.person.name}` +
    (reserve ? ". Others will see it's taken until you mark it purchased or release it." : "");
  const units = countsUnits(item), held = units ? myClaim(item, "reserve") : null;
  $("#buyCountRow").hidden = !units;
  if (units) {
    // Buying uses up your own reservation first, so its units are yours to buy on top of what's free.
    f.count.max = String(Math.max(1, unitsFree(item) + (reserve || !held ? 0 : held.count)));
    f.count.value = String(!reserve && held ? held.count : 1);
  }
  f.by.value = (held && held.by) || (!units && item.reserved_mine && item.reserved_by) || store.get("wl.buyer") ||
    (state.me.source === "lan" ? "" : state.me.name);
  $("#buyDlg").showModal();
  f.by.focus(); f.by.select();
}

async function saveBuy(e) {
  e.preventDefault();
  const by = e.target.by.value.trim();
  const { item, reserve } = state.buying;
  const body = reserve ? { reserved: true, by } : { purchased: true, by };
  if (countsUnits(item)) body.count = Number(e.target.count.value);
  try {
    await api(`/api/items/${item.id}/${reserve ? "reserve" : "purchase"}`, { method: "POST", body });
    if (state.me.source === "lan") store.set("wl.buyer", by);
    $("#buyDlg").close();
    toast(reserve ? "Reserved" : "Marked as purchased");
    await refresh();
  } catch (err) { $("#buyErr").textContent = err.message; }
}

async function archiveAll() {
  const p = state.person;
  const n = state.items.filter(i => i.purchased).length;
  if (!confirm(`Move the ${n} purchased item${n === 1 ? "" : "s"} on ${p.name}'s list to History? ` +
               `${p.name} will be able to see them there, including who gave them.`)) return;
  try {
    await api(`/api/people/${p.id}/archive`, { method: "POST", body: {} });
    toast("Moved to History");
    await refresh();
  } catch (err) { toast(err.message); }
}

// ------------------------------------------------------------ list actions
async function onListClick(e) {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const item = state.items.find(i => i.id === Number(b.dataset.id));
  if (!item) return;
  try {
    switch (b.dataset.act) {
      case "buy": return openBuyDialog(item);
      case "reserve": return openBuyDialog(item, "reserve");
      case "photo": return openPhoto(item);
      case "edit": return openItemDialog(item);
      case "unbuy": {
        // An item that wants several says whose purchase (claim) to undo.
        const c = (item.claims || []).find(x => x.id === Number(b.dataset.claim));
        if (!confirm(`Undo "${item.name}" being purchased by ${c ? c.by : item.purchased_by}?`)) return;
        await api(`/api/items/${item.id}/purchase`,
                  { method: "POST", body: c ? { purchased: false, claim_id: c.id } : { purchased: false } });
        break;
      }
      case "release": {
        const c = (item.claims || []).find(x => x.id === Number(b.dataset.claim));
        const mine = c ? c.mine : item.reserved_mine;
        if (!confirm(mine ? `Release "${item.name}" so someone else can get it?`
          : `Release ${c ? c.by : item.reserved_by}'s reservation of "${item.name}"?`)) return;
        await api(`/api/items/${item.id}/reserve`,
                  { method: "POST", body: c ? { reserved: false, claim_id: c.id } : { reserved: false } });
        break;
      }
      case "archive": case "restore":
        await api(`/api/items/${item.id}/archive`, { method: "POST", body: { archived: b.dataset.act === "archive" } });
        toast(b.dataset.act === "archive" ? "Moved to History" : "Back on the list");
        break;
      case "del":
        deleteWithUndo(item);
        return;
      case "up": case "down":
        await api(`/api/items/${item.id}/move`, { method: "POST", body: { dir: b.dataset.act } });
        break;
    }
    await refresh();
  } catch (err) { toast(err.message); }
}

// ------------------------------------------------------------ drag to reorder
// Pointer Events rather than HTML5 drag and drop, which phones don't support. Only rows with a
// handle (the same ones that get the arrows) can be dragged or dropped on.

// The whole order after a drop: dragId moves to just before beforeId, or to the end when it is null.
function dropOrder(ids, dragId, beforeId) {
  const out = ids.filter(id => id !== dragId);
  const at = beforeId == null ? -1 : out.indexOf(beforeId);
  out.splice(at < 0 ? out.length : at, 0, dragId);
  return out;
}

// Where a drop at height y lands: before the first other row whose middle is below y, else at the end.
// rows: [{ id, top, bottom }] in screen order, without the row being dragged.
function dropBefore(rows, y) {
  const r = rows.find(r => y < (r.top + r.bottom) / 2);
  return r ? r.id : null;
}

// Sends the whole order, not just what is shown: bought items may be hidden by the checkbox, and an
// item with a delete waiting out its undo window is still on the server, so it keeps its old slot.
async function dropItem(dragId, beforeId) {
  const ids = dropOrder(state.ids, dragId, beforeId);
  const pos = new Map(ids.map((id, n) => [id, n]));
  state.ids = ids;
  state.items = state.items.map(i => ({ ...i, position: pos.get(i.id) ?? i.position }));
  renderItems(); // show it where it was dropped while the request goes out
  try {
    await api(`/api/people/${state.person.id}/order`, { method: "PUT", body: { ids } });
  } catch (err) { toast(err.message); }
  await refresh().catch(() => {});
}

let drag = null;
const dragRows = () => [...$("#items").querySelectorAll(".handle")].map(h => h.closest("li"));

function startDrag(e) {
  const handle = e.target.closest(".handle");
  if (!handle || drag || !e.isPrimary || (e.pointerType === "mouse" && e.button !== 0)) return;
  e.preventDefault();
  const li = handle.closest("li");
  const rows = dragRows();
  const next = rows[rows.indexOf(li) + 1];
  drag = { id: Number(handle.dataset.id), li, pointerId: e.pointerId, y: e.clientY, startY: e.clientY + scrollY,
           next: next ? Number(next.querySelector(".handle").dataset.id) : null, before: undefined };
  try { handle.setPointerCapture(e.pointerId); } catch { /* the move and up events still bubble here */ }
  li.classList.add("dragging");
  document.body.classList.add("reordering");
}

function moveDrag(e) {
  if (!drag || e.pointerId !== drag.pointerId) return;
  e.preventDefault();
  drag.y = e.clientY;
  const edge = 56; // near the top or bottom of the screen, scroll so long lists can be crossed
  if (e.clientY < edge) scrollBy(0, -12);
  else if (e.clientY > innerHeight - edge) scrollBy(0, 12);
  drag.li.style.transform = `translateY(${drag.y + scrollY - drag.startY}px)`;
  const others = dragRows().filter(li => li !== drag.li);
  drag.before = dropBefore(others.map(li => {
    const r = li.getBoundingClientRect();
    return { id: Number(li.querySelector(".handle").dataset.id), top: r.top, bottom: r.bottom };
  }), drag.y);
  for (const li of others) li.classList.remove("drop-before", "drop-after");
  const mark = drag.before == null ? others.at(-1) : others.find(li => Number(li.querySelector(".handle").dataset.id) === drag.before);
  if (mark) mark.classList.add(drag.before == null ? "drop-after" : "drop-before");
}

function endDrag(drop) {
  const d = drag;
  if (!d) return;
  drag = null;
  d.li.classList.remove("dragging");
  d.li.style.transform = "";
  document.body.classList.remove("reordering");
  for (const li of dragRows()) li.classList.remove("drop-before", "drop-after");
  // Never moved, or dropped back where it was: nothing to send.
  if (drop && d.before !== undefined && d.before !== d.next) dropItem(d.id, d.before);
}

// ------------------------------------------------------------ settings
async function openSettings() {
  $("#setErr").textContent = "";
  await renderSettings();
  $("#setDlg").showModal();
}

async function renderSettings() {
  const people = await api("/api/people");
  $("#addPersonForm").owner_email.hidden = !state.me.admin;
  $("#peopleList").innerHTML = people.map((p, idx) => `
    <li>
      <input type="color" class="swatch" data-color-id="${p.id}" value="${colorOf(p)}" aria-label="Color for ${esc(p.name)}" title="Tab color">
      <span class="grow">${esc(p.name)}<span class="sub">${p.owner_email ? esc(p.owner_email) : "No email set"}</span></span>
      <button class="btn small" data-pact="up" data-id="${p.id}" ${idx === 0 ? "disabled" : ""} aria-label="Move left">↑</button>
      <button class="btn small" data-pact="down" data-id="${p.id}" ${idx === people.length - 1 ? "disabled" : ""} aria-label="Move right">↓</button>
      <button class="btn small" data-pact="about" data-id="${p.id}">Sizes</button>
      <button class="btn small" data-pact="edit" data-id="${p.id}">Edit</button>
      <button class="btn small danger" data-pact="del" data-id="${p.id}">Delete</button>
    </li>`).join("") || '<li class="muted">No lists yet.</li>';
  state._setPeople = people;

  const m = await api("/api/members");
  const rows = m.admins.map(a => `<li><span class="grow">${esc(a)}<span class="sub">Admin (set on the server) · can edit</span></span></li>`);
  for (const x of m.members) {
    if (m.admins.includes(x.email)) continue;
    rows.push(`<li><span class="grow">${esc(x.display_name)}<span class="sub">${esc(x.email)} · ${x.role === "editor" ? "can edit" : "can check off"}</span></span>
      <button class="btn small" data-mact="edit" data-email="${esc(x.email)}">Edit</button>
      <button class="btn small danger" data-mact="del" data-email="${esc(x.email)}">Remove</button></li>`);
  }
  $("#memberList").innerHTML = rows.join("") || '<li class="muted">No one added yet.</li>';
  state._members = m.members;
}

function openAboutDialog(p) {
  state.aboutFor = p.id;
  const f = $("#aboutForm");
  f.reset();
  f.about.value = p.about || "";
  $("#aboutErr").textContent = "";
  $("#aboutTitle").textContent = `Sizes and preferences for ${p.name}`;
  $("#aboutDlg").showModal();
  f.about.focus();
}

async function saveAbout(e) {
  e.preventDefault();
  try {
    await api(`/api/people/${state.aboutFor}`, { method: "PATCH", body: { about: e.target.about.value } });
    $("#aboutDlg").close();
    await renderSettings();
  } catch (err) { $("#aboutErr").textContent = err.message; }
}

async function onSettingsClick(e) {
  const pb = e.target.closest("button[data-pact]");
  const mb = e.target.closest("button[data-mact]");
  $("#setErr").textContent = "";
  try {
    if (pb) {
      const id = Number(pb.dataset.id);
      const p = state._setPeople.find(x => x.id === id);
      if (pb.dataset.pact === "del") {
        if (!confirm(`Delete ${p.name}'s list and all of its items?`)) return;
        await api(`/api/people/${id}`, { method: "DELETE", body: {} });
      } else if (pb.dataset.pact === "about") {
        openAboutDialog(p);
        return;
      } else if (pb.dataset.pact === "edit") {
        const name = prompt("Name", p.name); if (name === null) return;
        const body = { name };
        if (state.me.admin) {
          const owner = prompt("Their email (leave blank for none). Their own tab will hide purchases.", p.owner_email || "");
          if (owner === null) return;
          body.owner_email = owner;
        }
        await api(`/api/people/${id}`, { method: "PATCH", body });
      } else {
        await api(`/api/people/${id}`, { method: "PATCH", body: { move: pb.dataset.pact } });
      }
    } else if (mb) {
      const email = mb.dataset.email;
      if (mb.dataset.mact === "del") {
        if (!confirm(`Remove ${email}? They can still sign in if Cloudflare Access allows them, as a check-off-only user.`)) return;
        await api(`/api/members/${encodeURIComponent(email)}`, { method: "DELETE", body: {} });
      } else {
        const x = state._members.find(m => m.email === email);
        const f = $("#addMemberForm");
        f.email.value = x.email; f.display_name.value = x.display_name; f.role.value = x.role;
        f.display_name.focus();
        return;
      }
    } else return;
    await renderSettings();
  } catch (err) { $("#setErr").textContent = err.message; }
}

// ------------------------------------------------------------ wiring
document.addEventListener("DOMContentLoaded", () => {
  $("#tabs").addEventListener("click", e => {
    const t = e.target.closest(".tab");
    if (t) selectPerson(Number(t.dataset.id)).catch(err => toast(err.message));
  });
  $("#sort").addEventListener("change", e => { store.set("wl.sort", e.target.value); renderItems(); });
  $("#showBought").addEventListener("change", e => { store.set("wl.showBought", e.target.checked ? "1" : "0"); renderItems(); });
  $("#occasion").addEventListener("change", e => { state.occasion = e.target.value; renderItems(); });
  $("#historyBtn").addEventListener("click", () => {
    state.view = state.view === "history" ? "list" : "history";
    if (state.current) selectPerson(state.current).catch(err => toast(err.message));
  });
  $("#archiveAllBtn").addEventListener("click", archiveAll);
  $("#items").addEventListener("click", onListClick);
  $("#items").addEventListener("pointerdown", startDrag);
  document.addEventListener("pointermove", moveDrag, { passive: false });
  document.addEventListener("pointerup", e => { if (drag && e.pointerId === drag.pointerId) endDrag(true); });
  document.addEventListener("pointercancel", e => { if (drag && e.pointerId === drag.pointerId) endDrag(false); });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && drag) endDrag(false); });
  $("#addBtn").addEventListener("click", () => state.person ? openItemDialog(null) : openSettings());
  $("#itemForm").addEventListener("submit", saveItem);
  $("#itemForm").addEventListener("change", e => {
    if (e.target.name === "kind") setKind(e.currentTarget, e.target.value);
    if (e.target.name === "url") lookUpLink();
  });
  $("#itemForm").addEventListener("input", e => {
    if (e.target.name === "url" && e.inputType === "insertFromPaste") lookUpLink();
    else if (state.link.found) renderLinkOffer(); // the offer only lists fields that are still empty
  });
  $("#linkFill").addEventListener("click", fillFromLink);
  $("#buyForm").addEventListener("submit", saveBuy);
  $("#aboutForm").addEventListener("submit", saveAbout);
  // photos: picker, paste, drag-and-drop, viewer
  $("#photoPick").addEventListener("click", () => $("#photoInput").click());
  $("#photoInput").addEventListener("change", e => takePhoto(e.target.files[0]));
  $("#photoRemove").addEventListener("click", () => {
    state.photo.blob = null;
    state.photo.remove = true;
    $("#photoInput").value = "";
    setPreview(null);
    $("#photoHint").textContent = "Photo will be removed when you save.";
  });
  $("#itemDlg").addEventListener("paste", e => {
    const file = imageFrom(e.clipboardData);
    if (file) { e.preventDefault(); takePhoto(file); }
  });
  const form = $("#itemForm");
  form.addEventListener("dragover", e => { e.preventDefault(); form.classList.add("dragging"); });
  form.addEventListener("dragleave", e => { if (!form.contains(e.relatedTarget)) form.classList.remove("dragging"); });
  form.addEventListener("drop", e => {
    e.preventDefault();
    form.classList.remove("dragging");
    takePhoto(imageFrom(e.dataTransfer));
  });
  $("#itemDlg").addEventListener("close", () => { setPreview(null); resetLink(null); });
  $("#photoDlg").addEventListener("click", () => $("#photoDlg").close());
  $("#settingsBtn").addEventListener("click", () => openSettings().catch(err => toast(err.message)));
  $("#lanList").addEventListener("click", onLanPick);
  $("#lanWhoBtn").addEventListener("click", async () => {
    if (!(await openLanPicker())) return;
    renderLanWho();
    await refresh().catch(err => toast(err.message));
  });
  $("#setDlg").addEventListener("click", onSettingsClick);
  $("#peopleList").addEventListener("change", async e => {
    const input = e.target.closest("input[data-color-id]");
    if (!input) return;
    try {
      await api(`/api/people/${input.dataset.colorId}`, { method: "PATCH", body: { color: input.value } });
      const p = state.people.find(x => x.id === Number(input.dataset.colorId));
      if (p) { p.color = input.value; renderTabs(); }
    } catch (err) { $("#setErr").textContent = err.message; }
  });
  $("#setDlg").addEventListener("close", () => refresh().catch(() => {}));
  $("#addPersonForm").addEventListener("submit", async e => {
    e.preventDefault();
    const f = e.target;
    try {
      await api("/api/people", { method: "POST", body: { name: f.name.value, owner_email: state.me.admin ? f.owner_email.value : "", color: f.color.value } });
      f.reset(); await renderSettings();
    } catch (err) { $("#setErr").textContent = err.message; }
  });
  $("#addMemberForm").addEventListener("submit", async e => {
    e.preventDefault();
    const f = e.target;
    try {
      await api("/api/members", { method: "PUT", body: { email: f.email.value, display_name: f.display_name.value, role: f.role.value } });
      f.reset(); await renderSettings();
    } catch (err) { $("#setErr").textContent = err.message; }
  });
  document.querySelectorAll("dialog [data-close]").forEach(b => b.addEventListener("click", () => b.closest("dialog").close()));
  // Nothing may be lost when the page goes away: send pending deletes now, and let them outlive it.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") pendingDeletes.flush(true);
  });
  addEventListener("pagehide", () => { pendingDeletes.flush(true); });
  document.addEventListener("visibilitychange", () => {
    if (shouldRefresh({ visible: document.visibilityState === "visible", dialogOpen: !!$("dialog[open]"),
                        busy: state.refreshing, loadedAt: state.loadedAt, now: Date.now() })) backgroundRefresh();
  });
  boot();
});
