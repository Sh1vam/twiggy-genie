// Genie web UI: vanilla JS, no build step. No innerHTML anywhere: restaurant and dish text is untrusted data.
(() => {
"use strict";

const STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const STAGE_LABEL = { PLACED: "Placed", ACCEPTED: "Accepted", PREPARING: "Cooking", OUT_FOR_DELIVERY: "On the way", DELIVERED: "Delivered", CANCELLED: "Cancelled" };
const ALLERGENS = ["peanuts", "tree_nuts", "dairy", "gluten", "soy", "egg", "shellfish", "fish", "sesame"];
const DIETS = [["veg", "Veg"], ["jain", "Jain"], ["eggetarian", "Eggetarian"], ["nonveg", "Non-veg"]];
const DIET_LABEL = Object.fromEntries(DIETS);

const S = { group: null, token: null, meta: {}, me: null, cart: null, orders: new Map(), busy: false, voiceOut: false, lang: "en-IN", live: null, rec: null, seen: new Set(), queued: null };
const UI = { tracking: new Map() };

/* ---------------------------------------------------------------- tiny helpers */
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(3)) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid && kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const inr = (n) => "\u20b9" + Number(n || 0).toLocaleString("en-IN");
const tokenStore = {
  get() { try { return localStorage.getItem("twiggy_token"); } catch { return null; } },
  set(t) { try { t ? localStorage.setItem("twiggy_token", t) : localStorage.removeItem("twiggy_token"); } catch { /* private mode */ } },
};
const authHeader = () => (S.token ? { Authorization: `Bearer ${S.token}` } : {});
const mount = (node) => document.getElementById("app").replaceChildren(node);

async function api(path, { method = "GET", body } = {}) {
  const res = await fetch(path, { method, headers: { "Content-Type": "application/json", ...authHeader() }, body: body === undefined ? undefined : JSON.stringify(body) });
  let data = null;
  try { data = await res.json(); } catch { data = null; }
  if (res.status === 401 && S.token && !path.startsWith("/api/auth")) { signOut(false); throw new Error("Your session expired. Please sign in again."); }
  if (!res.ok) {
    const msg = data?.error?.message || (Array.isArray(data?.detail) ? data.detail.map((d) => d.msg).join("; ") : data?.detail) || `Request failed (${res.status})`;
    const err = new Error(msg);
    err.code = data?.error?.code;
    throw err;
  }
  return data;
}

async function* sse(path, { method = "GET", body, signal } = {}) {
  const res = await fetch(path, { method, signal, headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeader() }, body: body ? JSON.stringify(body) : undefined });
  if (!res.ok || !res.body) throw new Error(`Connection failed (${res.status}).`);
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buf += dec.decode(value, { stream: true });
    let cut;
    while ((cut = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, cut);
      buf = buf.slice(cut + 2);
      let event = "message";
      let data = "";
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) yield { event, data: JSON.parse(data) };
    }
  }
}

/* minimal, safe rich text: paragraphs, "- " bullets and **bold** */
function inline(s) {
  const out = [];
  const re = /\*\*(.+?)\*\*/g;
  let last = 0;
  let m;
  while ((m = re.exec(s))) {
    if (m.index > last) out.push(s.slice(last, m.index));
    out.push(h("strong", null, m[1]));
    last = re.lastIndex;
  }
  if (last < s.length) out.push(s.slice(last));
  return out;
}
function rich(el, text) {
  el.replaceChildren();
  let ul = null;
  for (const line of String(text || "").split("\n")) {
    const m = line.match(/^\s*[-\u2022]\s+(.*)$/);
    if (m) {
      if (!ul) { ul = h("ul"); el.append(ul); }
      ul.append(h("li", null, inline(m[1])));
      continue;
    }
    ul = null;
    if (line.trim()) el.append(h("p", null, inline(line)));
  }
}

/* ---------------------------------------------------------------- form bits */
const field = (label, input) => h("div", { class: "field" }, h("label", { for: input.id }, label), input);
const group = (label, el) => h("div", { class: "field" }, h("span", { class: "lbl" }, label), el);
const segmented = (name, value) => h("div", { class: "seg", role: "radiogroup" },
  DIETS.map(([v, label]) => h("label", null, h("input", { type: "radio", name, value: v, checked: v === value }), h("span", null, label))));
const chipPicker = (selected) => h("div", { class: "seg chips" },
  ALLERGENS.map((v) => h("label", null, h("input", { type: "checkbox", value: v, checked: selected.includes(v) }), h("span", null, v.replace("_", " ")))));
const radioValue = (root) => root.querySelector("input[type=radio]:checked")?.value;
const chipValues = (root) => [...root.querySelectorAll("input[type=checkbox]:checked")].map((i) => i.value);
const citySelect = (id, value) => h("select", { id }, (S.meta.cities || []).map((c) => h("option", { value: c, selected: c === value }, c)));

/* ---------------------------------------------------------------- sign in */
function authView(message) {
  let mode = "login";
  const err = h("p", { class: "error", role: "alert" }, message || "");
  const email = h("input", { type: "email", id: "email", required: true, autocomplete: "email" });
  const password = h("input", { type: "password", id: "password", required: true, minlength: "8", autocomplete: "current-password" });
  const name = h("input", { type: "text", id: "name", autocomplete: "name" });
  const city = citySelect("city");
  const address = h("input", { type: "text", id: "address", autocomplete: "street-address", placeholder: "Flat, street, area" });
  const budget = h("input", { type: "number", id: "budget", min: "50", max: "100000", value: "500" });
  const diet = segmented("diet", "veg");
  const allergens = chipPicker([]);
  const extra = h("div", { hidden: true }, field("Your name", name), h("div", { class: "row" }, field("City", city), field("Usual budget (\u20b9)", budget)),
    field("Delivery address", address), group("Diet", diet), group("Allergies (Genie will never order these)", allergens));
  const submit = h("button", { class: "btn primary", type: "submit" }, "Sign in");
  const tabs = {};
  const setMode = (m) => {
    mode = m;
    extra.hidden = m !== "signup";
    submit.textContent = m === "signup" ? "Create account" : "Sign in";
    tabs.login.setAttribute("aria-selected", String(m === "login"));
    tabs.signup.setAttribute("aria-selected", String(m === "signup"));
  };
  tabs.login = h("button", { type: "button", role: "tab", "aria-selected": "true", onclick: () => setMode("login") }, "Sign in");
  tabs.signup = h("button", { type: "button", role: "tab", "aria-selected": "false", onclick: () => setMode("signup") }, "Create account");
  const form = h("form", {
    onsubmit: async (e) => {
      e.preventDefault();
      err.textContent = "";
      submit.disabled = true;
      try {
        const body = mode === "login" ? { email: email.value, password: password.value } : {
          email: email.value, password: password.value, name: name.value, address: address.value, city: city.value,
          diet: radioValue(diet), allergens: chipValues(allergens), budget_inr: Number(budget.value || 500),
        };
        const r = await api(mode === "login" ? "/api/auth/login" : "/api/auth/signup", { method: "POST", body });
        S.token = r.token;
        tokenStore.set(r.token);
        await enterApp();
      } catch (ex) { err.textContent = ex.message; } finally { submit.disabled = false; }
    },
  }, field("Email", email), field("Password (8+ characters)", password), extra, submit, err);

  const demoDiet = segmented("demodiet", "veg");
  const demoAllergens = chipPicker(["peanuts"]);
  const demoCity = citySelect("democity");
  const demo = h("div", { class: "demo" }, h("p", { class: "fine" }, "Just looking? Start a throw-away account:"),
    group("Diet", demoDiet), group("Allergies", demoAllergens), field("City", demoCity),
    h("button", {
      class: "btn", type: "button", id: "demo-btn", onclick: async () => {
        try {
          const r = await api("/api/eval/token", { method: "POST", body: { diet: radioValue(demoDiet), allergens: chipValues(demoAllergens), city: demoCity.value, budget: 500 } });
          S.token = r.token;
          tokenStore.set(r.token);
          await enterApp();
        } catch (ex) { err.textContent = ex.message; }
      },
    }, "Start demo"));

  return h("main", { class: "auth" }, h("div", { class: "auth-card" },
    h("h1", { class: "brand" }, "Twiggy Genie", h("small", null, "Say what you feel like eating. Genie finds it, shows you the bill, and waits for your yes.")),
    h("div", { class: "tabs", role: "tablist" }, tabs.login, tabs.signup), form,
    h("button", { class: "btn sm ghost", type: "button", onclick: () => forgotModal(email.value) }, "Forgot password?"),
    h("p", { class: "fine" }, "Test login: veg@demo.twiggy.app / twiggy-demo-2026 (also jain@ and nonveg@)"),
    S.meta.demo_enabled === false ? null : demo));
}

/* ---------------------------------------------------------------- app shell */
function appView() {
  UI.tracking = new Map();
  UI.log = h("div", { id: "log", role: "log", "aria-live": "polite" });
  UI.input = h("textarea", { rows: "1", id: "composer", placeholder: "Something spicy under \u20b9300 in 30 minutes", "aria-label": "Message Genie" });
  UI.input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); submitComposer(); } });
  const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  UI.mic = Rec ? h("button", { type: "button", class: "icon", "aria-label": "Speak your order", "aria-pressed": "false", onclick: toggleMic }, "\ud83c\udfa4") : null;
  const langBtn = Rec ? h("button", { type: "button", class: "icon", "aria-label": "Voice language", onclick: () => { S.lang = S.lang === "en-IN" ? "hi-IN" : "en-IN"; langBtn.textContent = S.lang === "en-IN" ? "EN" : "\u0939\u093f"; } }, "EN") : null;
  const speaker = window.speechSynthesis ? h("button", { type: "button", class: "icon", "aria-label": "Read replies aloud", "aria-pressed": String(S.voiceOut), onclick: () => { S.voiceOut = !S.voiceOut; speaker.setAttribute("aria-pressed", String(S.voiceOut)); if (!S.voiceOut) window.speechSynthesis.cancel(); } }, "\ud83d\udd0a") : null;
  UI.send = h("button", { type: "submit", class: "icon send", "aria-label": "Send" }, "\u2191");
  const composer = h("form", { class: "composer", onsubmit: (e) => { e.preventDefault(); submitComposer(); } }, UI.mic, langBtn, UI.input, speaker, UI.send);
  UI.chips = h("div", { class: "chips" });
  UI.pill = h("span", { class: "pill" });
  const header = h("header", { class: "top" }, h("h1", { class: "brand" }, "Twiggy Genie"), UI.pill, UI.chips,
    h("div", { class: "actions" },
      h("button", { class: "btn sm", type: "button", onclick: groupModal }, "Group order"),
      h("button", { class: "btn sm", type: "button", onclick: connectModal }, "Connect assistant"),
      h("button", { class: "btn sm", type: "button", onclick: profileModal }, "Profile"),
      h("button", { class: "btn sm ghost", type: "button", onclick: resetChat }, "New chat"),
      h("button", { class: "btn sm ghost", type: "button", onclick: () => signOut(true) }, "Sign out")));
  UI.rail = h("aside", { class: "rail", "aria-label": "Your cart and orders" });
  const tab = (label, rail) => h("button", { type: "button", "aria-selected": String(!rail), onclick: (e) => { UI.shell.classList.toggle("show-rail", rail); [...e.target.parentNode.children].forEach((b) => b.setAttribute("aria-selected", String(b === e.target))); } }, label);
  UI.shell = h("div", { class: "shell" }, h("div", { class: "chatcol" }, header, UI.log, composer), UI.rail, h("nav", { class: "tabbar" }, tab("Chat", false), tab("Ticket", true)));
  return UI.shell;
}

function renderHeader() {
  const me = S.me;
  UI.pill.textContent = S.meta.llm_configured ? "LLM" : "rules mode";
  UI.pill.className = "pill" + (S.meta.llm_configured ? " llm" : "");
  UI.pill.title = S.meta.llm_configured ? `Using ${S.meta.llm_model}` : "No LLM key configured: Genie is using its keyword-based fallback.";
  UI.chips.replaceChildren(h("span", { class: "chip" }, me.city), h("span", { class: "chip" }, DIET_LABEL[me.diet]),
    ...me.allergens.map((a) => h("span", { class: "chip warn" }, "No " + a.replace("_", " "))), h("span", { class: "chip" }, `Budget ${inr(me.budget_inr)}`));
}

/* ---------------------------------------------------------------- the rail */
const fresh = (key) => { if (S.seen.has(key)) return ""; S.seen.add(key); return " new"; };
const sumRow = (label, v) => h("div", null, h("span", null, label), h("span", null, inr(v)));
const sums = (x) => h("div", { class: "sums" }, sumRow("Items", x.subtotal_inr), sumRow("Delivery", x.delivery_fee_inr), sumRow("Platform fee and tax", x.platform_fee_inr + x.taxes_inr),
  h("div", { class: "total" }, h("span", null, "Total"), h("span", null, inr(x.total_inr))));

async function cartCall(path, opts) {
  try { S.cart = await api(path, opts); renderRail(); } catch (e) { notice(e.message, "err"); }
}

function cartTicket(c) {
  if (!c || !c.items.length) {
    return h("section", { class: "ticket" }, h("p", { class: "kicker" }, "Your ticket"), h("h3", null, "Nothing on the rail yet"),
      h("p", { class: "empty" }, "Ask for food and it lands here first. Nothing is ordered until you say yes."));
  }
  const pct = Math.min(100, Math.round((100 * c.total_inr) / c.budget_inr));
  const qty = (i, n) => cartCall(`/api/cart/items/${encodeURIComponent(i.dish_id)}`, { method: "PATCH", body: { quantity: n } });
  return h("section", { class: "ticket cart" + fresh("cart:" + c.restaurant_id) },
    h("p", { class: "kicker" }, "On your ticket"), h("h3", null, c.restaurant_name),
    h("p", { class: "sub" }, c.restaurant_open ? `About ${c.eta_min} min to ${c.delivery_address}` : "Closed right now"),
    h("ul", { class: "lines" }, c.items.map((i) => h("li", null,
      h("span", { class: "step" },
        h("button", { type: "button", "aria-label": `One fewer ${i.name}`, onclick: () => qty(i, i.quantity - 1) }, "\u2212"),
        h("output", null, i.quantity),
        h("button", { type: "button", "aria-label": `One more ${i.name}`, onclick: () => qty(i, i.quantity + 1) }, "+")),
      h("span", { class: "nm" }, i.name, i.spice_level >= 3 ? h("small", null, "Spicy") : null),
      h("span", null, inr(i.line_total_inr))))),
    h("hr"), sums(c),
    h("div", { class: "meter" + (c.over_budget ? " over" : ""), title: `${inr(c.total_inr)} of ${inr(c.budget_inr)} budget` }, h("i", { style: `width:${pct}%` })),
    c.warnings.map((w) => h("p", { class: "warn-line" }, w)),
    h("div", { class: "btnrow" },
      h("button", { class: "btn primary", type: "button", onclick: () => send("Preview my cart and show me the total") }, "Preview order"),
      h("button", { class: "btn", type: "button", onclick: () => cartCall("/api/cart", { method: "DELETE" }) }, "Clear")));
}

async function cancelOrder(id) {
  try { await api(`/api/orders/${id}/cancel`, { method: "POST", body: { reason: "cancelled from the app" } }); await loadOrders(); renderRail(); refreshTracking(); } catch (e) { notice(e.message, "err"); }
}

function orderTicket(o) {
  const cancelled = o.status === "CANCELLED";
  const idx = STAGES.indexOf(o.status);
  const cls = (i) => (cancelled ? "" : o.status === "DELIVERED" || i < idx ? "done" : i === idx ? "now" : "");
  return h("section", { class: "ticket order" + (cancelled ? " cancelled" : "") + fresh("order:" + o.order_id), "data-order": o.order_id, "data-status": o.status },
    h("span", { class: `stamp ${o.status}` }, STAGE_LABEL[o.status]),
    h("p", { class: "kicker" }, o.order_id), h("h3", null, o.restaurant_name),
    h("p", { class: "sub" }, cancelled ? "Cancelled, you were not charged" : o.status === "DELIVERED" ? "Delivered" : `About ${o.eta_remaining_min} min to go`),
    h("ol", { class: "track", "aria-label": `Order status: ${STAGE_LABEL[o.status]}` }, STAGES.map((s, i) => h("li", { class: cls(i) }, h("span", { class: "dot" }), STAGE_LABEL[s]))),
    h("hr"), h("p", { class: "sub" }, o.items.map((i) => `${i.quantity}\u00d7 ${i.name}`).join(", ") + ` \u00b7 ${inr(o.total_inr)}`),
    o.cancellable ? h("div", { class: "btnrow" }, h("button", { class: "btn danger sm", type: "button", onclick: () => cancelOrder(o.order_id) }, "Cancel order")) : null);
}

const usualCard = (u) => h("section", { class: "ticket usual" }, h("p", { class: "kicker" }, "Your usual"), h("strong", null, u.restaurant_name),
  h("p", { class: "fine" }, u.dishes.map((d) => `${d.typical_quantity}\u00d7 ${d.name}`).join(", ")),
  h("button", { class: "btn sm", type: "button", onclick: () => send("Order my usual") }, "Order it again"));

function renderRail() {
  if (!UI.rail) return;
  const all = [...S.orders.values()].sort((a, b) => b.placed_at.localeCompare(a.placed_at));
  const active = all.filter((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
  const past = all.filter((o) => ["DELIVERED", "CANCELLED"].includes(o.status)).slice(0, 2);
  UI.rail.replaceChildren(h("div", { class: "bar", "aria-hidden": "true" }), ...(S.group ? [groupTicket(S.group)] : []), cartTicket(S.cart), ...active.map(orderTicket),
    ...(S.me?.usual && !active.length ? [usualCard(S.me.usual)] : []), ...past.map(orderTicket));
}

function refreshTracking() {
  for (const [id, slots] of UI.tracking) {
    const o = S.orders.get(id);
    if (o) slots.forEach((slot) => slot.replaceChildren(orderTicket(o)));
  }
}
function upsertOrder(o) {
  const before = S.orders.get(o.order_id);
  S.orders.set(o.order_id, o);
  renderRail();
  refreshTracking();
  if (before && before.status !== o.status && o.status === "DELIVERED") {
    notice(`Order ${o.order_id} from ${o.restaurant_name} has been delivered.`);
    api("/api/me").then((me) => { S.me = me; renderRail(); }).catch(() => {});
  }
}
async function loadOrders() {
  const list = await api("/api/orders");
  S.orders = new Map(list.map((o) => [o.order_id, o]));
}

async function connectLive() {
  S.live?.abort();
  const ctl = new AbortController();
  S.live = ctl;
  let wait = 1000;
  while (!ctl.signal.aborted && S.token) {
    // a hidden tab holds no connection open (each one is a running serverless function and database queries)
    if (document.hidden) { await new Promise((r) => setTimeout(r, 1500)); continue; }
    try {
      for await (const { event, data } of sse("/api/stream", { signal: ctl.signal })) {
        wait = 1000;
        if (event === "cart") { S.cart = data.cart; renderRail(); }
        if (event === "order") upsertOrder(data.order);
        if (event === "group") { S.group = data.group; renderRail(); }
        if (document.hidden) break;
      }
    } catch { if (ctl.signal.aborted) return; }
    await new Promise((r) => setTimeout(r, wait));
    wait = Math.min(wait * 2, 15000);
  }
}

/* ---------------------------------------------------------------- chat */
const scrollDown = () => { UI.log.scrollTop = UI.log.scrollHeight; };
const notice = (text, kind = "notice") => { if (UI.log) { UI.log.append(h("div", { class: `msg ${kind}`, role: kind === "err" ? "alert" : null }, text)); scrollDown(); } };
const addUser = (text) => { const el = h("div", { class: "msg user" }); rich(el, text); UI.log.append(el); };
const argsLine = (a) => { const s = Object.entries(a || {}).map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`).join(", "); return s.length > 80 ? s.slice(0, 80) + "\u2026" : s; };
const pretty = (s) => { try { return JSON.stringify(JSON.parse(s), null, 2); } catch { return s || ""; } };
const quickReplies = (pairs) => h("div", { class: "quick" }, pairs.map(([label, fn], i) => h("button", { type: "button", class: "btn" + (i === 0 ? " primary" : ""), onclick: fn }, label)));

function previewCard(p) {
  document.querySelectorAll(".preview-card .btnrow").forEach((n) => n.remove());          // only the newest preview is live
  const card = h("section", { class: "ticket preview-card" }, h("p", { class: "kicker" }, "Order preview"), h("h3", null, p.restaurant_name),
    h("p", { class: "sub" }, `About ${p.eta_min} min \u00b7 ${p.delivery_address}`),
    h("ul", { class: "lines" }, p.items.map((i) => h("li", null, h("span", null, `${i.quantity}\u00d7`), h("span", { class: "nm" }, i.member ? `${i.name} (${i.member})` : i.name), h("span", null, inr(i.line_total_inr))))),
    h("hr"), sums(p),
    p.acknowledgement_required ? h("p", { class: "warn-line" }, `This is large or over your ${inr(p.budget_inr)} budget, so Genie will ask you to confirm twice.`) : null);
  const approve = () => {
    card.querySelector(".btnrow")?.remove();
    card.append(h("p", { class: "approved" }, p.acknowledgement_required ? "First confirmation sent" : "Approved"));
    send("", p.confirmation_id);
  };
  card.append(h("div", { class: "btnrow" },
    h("button", { class: "btn primary place", type: "button", onclick: approve }, `Place order \u00b7 ${inr(p.total_inr)}`),
    h("button", { class: "btn", type: "button", onclick: () => { UI.input.placeholder = "Make it two, or swap for something less spicy"; UI.input.focus(); } }, "Change something")));
  return card;
}

function assistantTurn() {
  let text = "";
  let count = 0;
  const calls = new Map();
  const list = h("div", { class: "tl" });
  const summary = h("summary", null, "Working");
  const trace = h("details", { class: "trace", hidden: true }, summary, list);
  const body = h("div", { class: "body cursor" });
  const cards = h("div");
  const el = h("div", { class: "msg genie" }, trace, body, cards);
  UI.log.append(el);
  return {
    append(d) { text += d; rich(body, text); },
    replace(t) { text = t; rich(body, text); },
    tool(c) {
      count += 1;
      trace.hidden = false;
      trace.open = true;
      summary.textContent = `Using Twiggy tools (${count})`;
      const row = h("div", { class: "call" }, h("span", { class: "dot" }), h("span", { class: "nm" }, c.name), h("span", { class: "sum" }, argsLine(c.args)));
      const raw = h("pre", null, JSON.stringify(c.args, null, 2));
      list.append(row, h("details", null, h("summary", null, "arguments and result"), raw));
      calls.set(c.id, { row, raw, args: c.args });
    },
    result(r) {
      const x = calls.get(r.id);
      if (!x) return;
      x.row.classList.add(r.blocked ? "blocked" : r.ok ? "ok" : "bad");
      x.row.lastChild.textContent = (r.blocked ? "stopped by a safety check: " : "") + r.summary;
      if (r.result) x.raw.textContent = `args: ${JSON.stringify(x.args)}\n\nresult: ${pretty(r.result)}`;
    },
    card(node) { cards.append(node); },
    tracking(o) {
      const slot = h("div", { class: "tracking" }, orderTicket(o));
      UI.tracking.set(o.order_id, [...(UI.tracking.get(o.order_id) || []), slot]);
      cards.append(slot);
    },
    error(t) { cards.append(h("div", { class: "msg err", role: "alert" }, t)); },
    done(d) {
      if (count) {
        trace.open = false;
        summary.textContent = `${count} tool call${count > 1 ? "s" : ""}` + (d.latency_ms ? `, ${(d.latency_ms / 1000).toFixed(1)}s` : "");
      }
      const p = d.pending;
      if (p && p.requires_ack && p.approvals === 1) {
        cards.append(quickReplies([[`Yes, ${inr(p.total_inr)} is right`, () => { document.querySelectorAll(".quick").forEach((q) => q.remove()); send("", p.id); }],
          ["No, hold on", () => send("No, wait")]]));
      }
    },
    finish() { body.classList.remove("cursor"); speak(text); },
  };
}

function onEvent(turn, event, data) {
  if (event === "text") turn.append(data.delta);
  else if (event === "text_replace") turn.replace(data.text);
  else if (event === "tool_call") turn.tool(data);
  else if (event === "tool_result") turn.result(data);
  else if (event === "cart") { S.cart = data.cart; renderRail(); }
  else if (event === "preview") turn.card(previewCard(data.preview));
  else if (event === "order") { const isNew = !UI.tracking.has(data.order.order_id); upsertOrder(data.order); if (isNew) turn.tracking(data.order); }
  else if (event === "order_status") loadOrders().then(() => { renderRail(); refreshTracking(); }).catch(() => {});
  else if (event === "notice") notice(data.text);
  else if (event === "error") turn.error(data.message);
  else if (event === "done") turn.done(data);
  scrollDown();
}

async function send(text, approve) {
  text = (text || "").trim();
  if (!text && !approve) return;
  if (S.busy) { S.queued = [text, approve]; return; }   // e.g. "Place order" clicked while the reply is still streaming
  S.busy = true;
  UI.send.disabled = true;
  UI.log.querySelector(".starters")?.remove();
  document.querySelectorAll(".quick").forEach((q) => q.remove());
  addUser(text || "Yes, place the order.");
  const turn = assistantTurn();
  scrollDown();
  try {
    for await (const { event, data } of sse("/api/chat/stream", { method: "POST", body: { message: text, approve: approve || null } })) onEvent(turn, event, data);
  } catch (e) { turn.error(e.message); } finally {
    turn.finish();
    S.busy = false;
    UI.send.disabled = false;
    scrollDown();
  }
  const next = S.queued;
  S.queued = null;
  if (next && UI.log) send(...next);
}
function submitComposer() {
  const v = UI.input.value;
  if (S.busy || !v.trim()) return;
  UI.input.value = "";
  send(v);
}

function starters() {
  const hour = new Date().getHours();     // suggestions follow the time of day
  const [meal, byTime] = hour < 11 ? ["breakfast", ["A masala dosa for breakfast", "Something light under \u20b9200"]]
    : hour < 16 ? ["lunch", ["Lunch under \u20b9400", "Something spicy that arrives in 30 minutes"]]
    : hour < 19 ? ["a snack", ["A snack under \u20b9200", "Pav bhaji under \u20b9400"]]
    : hour < 23 ? ["dinner", ["Dinner for two under \u20b9800", "Something spicy under \u20b9300 that arrives in 30 minutes"]]
    : ["a late-night bite", ["A dessert under \u20b9200", "Surprise me with something quick"]];
  const ideas = [...byTime, "Order two masala dosas", S.me?.usual ? "Order my usual" : "Order 10 masala dosas for the office"];
  const first = S.me?.name && S.me.name !== "Eval user" ? `, ${S.me.name.split(" ")[0]}` : "";
  UI.log.append(h("div", { class: "starters" }, h("h2", null, `What would you like for ${meal}${first}?`),
    h("p", null, "Genie searches, fills your ticket and waits for your yes before ordering."),
    ideas.map((t) => h("button", { type: "button", class: "starter", onclick: () => send(t) }, t))));
}

async function loadHistory() {
  const { messages } = await api("/api/chat/history");
  if (!messages.length) { starters(); return; }
  for (const m of messages) {
    if (m.role === "user") { addUser(m.text); continue; }
    const turn = assistantTurn();
    (m.trace || []).forEach((t, i) => { turn.tool({ id: "h" + i, name: t.name, args: t.args }); turn.result({ id: "h" + i, ok: t.ok, blocked: t.blocked, summary: t.summary }); });
    turn.append(m.text);
    turn.done({});
    const voice = S.voiceOut;
    S.voiceOut = false;
    turn.finish();
    S.voiceOut = voice;
  }
  scrollDown();
}

async function resetChat() {
  if (S.busy) return;
  await api("/api/chat/reset", { method: "POST" });
  UI.log.replaceChildren();
  UI.tracking.clear();
  starters();
}

/* ---------------------------------------------------------------- voice (browser speech APIs) */
function toggleMic() {
  if (S.rec) { S.rec.stop(); return; }
  const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
  const r = new Rec();
  r.lang = S.lang;
  r.interimResults = true;
  let final = "";
  r.onresult = (e) => {
    let t = "";
    for (const res of e.results) t += res[0].transcript;
    UI.input.value = t;
    if (e.results[e.results.length - 1].isFinal) final = t;
  };
  r.onend = () => { S.rec = null; UI.mic.setAttribute("aria-pressed", "false"); if (final.trim()) submitComposer(); };
  r.onerror = () => {};
  S.rec = r;
  UI.mic.setAttribute("aria-pressed", "true");
  r.start();
}
function speak(text) {
  if (!S.voiceOut || !window.speechSynthesis || !text) return;
  const u = new window.SpeechSynthesisUtterance(text.replace(/[*_#`]/g, ""));
  u.lang = S.lang;
  window.speechSynthesis.cancel();
  window.speechSynthesis.speak(u);
}

/* ---------------------------------------------------------------- dialogs */
function modal(title, ...kids) {
  const esc = (e) => e.key === "Escape" && close();
  const overlay = h("div", { class: "overlay", onclick: (e) => e.target === overlay && close() },
    h("div", { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
      h("button", { class: "btn sm close", type: "button", onclick: () => close() }, "Close"), h("h2", null, title), kids));
  function close() { overlay.remove(); document.removeEventListener("keydown", esc); }
  document.addEventListener("keydown", esc);
  document.body.append(overlay);
  return close;
}

function tokenBlock(token, url) {
  const snippets = [
    ["Claude (web, desktop, mobile): custom connector", `Customize > Connectors > Add custom connector\nURL: ${url}   (must be public HTTPS: Claude connects from Anthropic's cloud)\nRequest headers:  Authorization  =  Bearer ${token}`],
    ["Claude Code (terminal)", `claude mcp add --transport http twiggy ${url} --header "Authorization: Bearer ${token}"`],
    ["Claude Desktop with a localhost server: claude_desktop_config.json (mcp-remote bridge)", JSON.stringify({ mcpServers: { twiggy: { command: "npx", args: ["-y", "mcp-remote", url, "--header", "Authorization:${AUTH_HEADER}"], env: { AUTH_HEADER: `Bearer ${token}` } } } }, null, 2)],
    ["Cursor: .cursor/mcp.json", JSON.stringify({ mcpServers: { twiggy: { url, headers: { Authorization: `Bearer ${token}` } } } }, null, 2)],
    ["MCP Inspector", `npx @modelcontextprotocol/inspector\n# Transport: Streamable HTTP\n# URL: ${url}\n# Header: Authorization: Bearer ${token}`],
  ];
  return h("div", null, h("p", { class: "fine" }, "Shown once. Treat it like a password."),
    h("div", { class: "tokenbox" }, h("span", { id: "new-token" }, token), h("button", { class: "btn sm", type: "button", onclick: () => navigator.clipboard?.writeText(token) }, "Copy")),
    snippets.map(([t, code]) => h("details", null, h("summary", null, t), h("pre", { class: "code" }, code))));
}

function connectModal() {
  const url = S.meta.mcp_url || `${location.origin}/mcp`;
  const out = h("div");
  const list = h("ul", { class: "toklist" });
  const refresh = async () => {
    const { tokens } = await api("/api/me/mcp-tokens");
    list.replaceChildren(...(tokens.length ? tokens.map((t) => h("li", null, h("span", null, `${t.label}, created ${new Date(t.created_at).toLocaleDateString()}`),
      h("button", { class: "btn danger sm", type: "button", onclick: async () => { await api(`/api/me/mcp-tokens/${t.id}`, { method: "DELETE" }); refresh(); } }, "Revoke")))
      : [h("li", null, "No assistant tokens yet.")]));
  };
  modal("Connect your AI assistant",
    h("p", { class: "fine" }, "Claude, Cursor or any MCP client can order through the same tools, safety checks and confirmation step Genie uses."),
    field("MCP server URL", h("input", { type: "text", id: "mcpurl", readonly: true, value: url })),
    h("button", { class: "btn primary", type: "button", id: "mint", onclick: async () => { const r = await api("/api/me/mcp-tokens", { method: "POST", body: { label: "assistant" } }); out.replaceChildren(tokenBlock(r.token, url)); refresh(); } }, "Create access token"),
    out, h("h3", null, "Active tokens"), list);
  refresh();
}

function profileModal() {
  const me = S.me;
  const err = h("p", { class: "error", role: "alert" });
  const name = h("input", { type: "text", id: "pname", value: me.name });
  const address = h("input", { type: "text", id: "paddress", value: me.address });
  const city = citySelect("pcity", me.city);
  const budget = h("input", { type: "number", id: "pbudget", min: "50", value: me.budget_inr });
  const diet = segmented("pdiet", me.diet);
  const allergens = chipPicker(me.allergens);
  const close = modal("Your profile",
    field("Name", name), h("div", { class: "row" }, field("City", city), field("Usual budget (\u20b9)", budget)), field("Delivery address", address),
    group("Diet", diet), group("Allergies (Genie will never order these)", allergens), err,
    h("button", {
      class: "btn primary", type: "button", onclick: async () => {
        try {
          S.me = await api("/api/me", { method: "PATCH", body: { name: name.value, address: address.value, city: city.value, budget_inr: Number(budget.value), diet: radioValue(diet), allergens: chipValues(allergens) } });
          S.cart = await api("/api/cart");
          renderHeader();
          renderRail();
          close();
        } catch (ex) { err.textContent = ex.message; }
      },
    }, "Save profile"));
}

/* ---------------------------------------------------------------- group orders and password reset */
function groupTicket(g) {
  const o = g.order;
  const leave = async () => {
    try { await api("/api/group", { method: "DELETE" }); S.group = null; renderRail(); } catch (e) { notice(e.message, "err"); }
  };
  const status = o ? `Order ${o.order_id}: ${STAGE_LABEL[o.status]}` : g.restaurant_name ? `Ordering from ${g.restaurant_name}` : "Share the code. The first dish picks the restaurant.";
  return h("section", { class: "ticket" }, h("p", { class: "kicker" }, "Group order"), h("h3", null, `Code ${g.code}`), h("p", { class: "sub" }, status),
    g.members.map((m) => h("p", { class: "sub" }, h("strong", null, `${m.name}${m.host ? " (host)" : ""}${m.you ? " (you)" : ""}: ${inr(m.subtotal_inr)}`), h("br"),
      m.lines.map((l) => `${l.quantity}\u00d7 ${l.name}`).join(", ") || "Nothing yet")),
    h("div", { class: "sums" }, h("div", { class: "total" }, h("span", null, "Group items"), h("span", null, inr(g.total_inr)))),
    h("div", { class: "btnrow" },
      !o && g.is_host && g.total_inr ? h("button", { class: "btn primary sm", type: "button", onclick: () => send("checkout") }, "Check out group") : null,
      h("button", { class: "btn sm", type: "button", onclick: leave }, o ? "Dismiss" : g.is_host ? "End group" : "Leave group")));
}

function groupModal() {
  if (S.group?.status === "open") { notice(`You are in group ${S.group.code}. See it in the Ticket panel.`); return; }
  const code = h("input", { type: "text", id: "gcode", maxlength: "6", autocomplete: "off" });
  const err = h("p", { class: "error", role: "alert" });
  const enter = async (path, body) => {
    try {
      S.group = (await api(path, { method: "POST", body })).group;
      renderRail();
      close();
      notice(`You are in group ${S.group.code}. Add dishes as usual; the Ticket panel shows everyone's.`);
    } catch (e) { err.textContent = e.message; }
  };
  const close = modal("Group order",
    h("p", { class: "fine" }, "Everyone adds dishes from one restaurant on their own device, and the host checks out once."),
    h("button", { class: "btn primary", type: "button", onclick: () => enter("/api/group") }, "Start a group"),
    field("Or join with a code", code),
    h("button", { class: "btn", type: "button", onclick: () => enter("/api/group/join", { code: code.value }) }, "Join group"), err);
}

function forgotModal(prefill) {
  const email = h("input", { type: "email", id: "femail", value: prefill || "" });
  const code = h("input", { type: "text", id: "fcode", autocomplete: "one-time-code" });
  const pass = h("input", { type: "password", id: "fpass", minlength: "8", autocomplete: "new-password" });
  const msg = h("p", { class: "fine", role: "status" });
  const attempt = async (fn) => { try { await fn(); } catch (e) { msg.textContent = e.message; } };
  const step2 = h("div", { hidden: true }, field("Code from the email", code), field("New password (8+ characters)", pass),
    h("button", { class: "btn primary", type: "button", onclick: () => attempt(async () => {
      const r = await api("/api/auth/reset", { method: "POST", body: { email: email.value, code: code.value, password: pass.value } });
      S.token = r.token;
      tokenStore.set(r.token);
      close();
      await enterApp();
    }) }, "Set new password"));
  const close = modal("Reset your password", field("Email", email),
    h("button", { class: "btn", type: "button", onclick: () => attempt(async () => {
      msg.textContent = (await api("/api/auth/forgot", { method: "POST", body: { email: email.value } })).message;
      step2.hidden = false;
    }) }, "Send code"), step2, msg);
}

/* ---------------------------------------------------------------- lifecycle */
async function signOut(revoke) {
  S.live?.abort();
  if (revoke && S.token) { try { await api("/api/auth/logout", { method: "POST" }); } catch { /* already gone */ } }
  S.token = null;
  S.me = null;
  S.cart = null;
  S.group = null;
  S.orders.clear();
  S.seen.clear();
  UI.rail = null;
  UI.log = null;
  tokenStore.set(null);
  mount(authView());
}

async function enterApp() {
  S.me = await api("/api/me");
  S.cart = await api("/api/cart");
  await loadOrders();
  S.group = (await api("/api/group")).group;
  mount(appView());
  renderHeader();
  renderRail();
  await loadHistory();
  connectLive();
}

async function boot() {
  try { S.meta = await api("/api/meta"); } catch { S.meta = {}; }
  S.token = tokenStore.get();
  if (S.token) {
    try { await enterApp(); return; } catch { S.token = null; tokenStore.set(null); }
  }
  mount(authView());
}
boot();
})();
