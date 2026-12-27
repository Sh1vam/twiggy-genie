// End-to-end smoke test of the Genie web UI (no browser needed): the real app.js in jsdom, talking to a running server.
//   npm i jsdom   &&   SIM_SECONDS_PER_MIN=0.2 uvicorn app.main:app   &&   node tests/ui/smoke.mjs http://127.0.0.1:8000
import { createRequire } from "node:module";
const require = createRequire(process.env.JSDOM_HOME ? process.env.JSDOM_HOME + "/" : import.meta.url);
const { JSDOM, VirtualConsole } = require("jsdom");

const BASE = process.argv[2] || "http://127.0.0.1:8000";
const errors = [];
const vc = new VirtualConsole();
vc.on("jsdomError", (e) => errors.push(String(e)));
vc.on("error", (e) => errors.push(String(e)));
const html = await (await fetch(BASE + "/")).text();
const js = await (await fetch(BASE + "/static/app.js")).text();
const dom = new JSDOM(html, { url: BASE + "/", pretendToBeVisual: true, runScripts: "outside-only", virtualConsole: vc });
const w = dom.window;
w.fetch = (input, init) => fetch(new URL(input, BASE), init);      // Node's fetch gives real streaming bodies
w.TextDecoder = TextDecoder;
w.AbortController = AbortController;
w.addEventListener("unhandledrejection", (e) => errors.push(String(e.reason)));
w.eval(js);

const $ = (s) => w.document.querySelector(s);
const $$ = (s) => [...w.document.querySelectorAll(s)];
async function until(fn, what, ms = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < ms) {
    const v = fn();
    if (v) return v;
    await new Promise((r) => setTimeout(r, 40));
  }
  throw new Error(`timeout waiting for ${what}\n--- page text (tail) ---\n${w.document.body.textContent.slice(-700)}`);
}
const step = (name) => console.log("ok -", name);
const click = (el) => el.dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
const say = async (text) => {
  await until(() => !$(".composer .send").disabled, "composer ready");
  $("#composer").value = text;
  $("form.composer").requestSubmit();
};

click(await until(() => $("#demo-btn"), "demo button"));
await until(() => $("#composer"), "chat shell");
if (!$(".chips").textContent.includes("No peanuts")) throw new Error("profile chips missing");
step("demo sign-in shows profile (veg, no peanuts)");

await say("Order a masala dosa");
const card = await until(() => $(".preview-card .btnrow .place"), "preview card");
if (!/1\u00d7/.test($(".preview-card").textContent) || !/Masala Dosa/.test($(".preview-card").textContent)) throw new Error("wrong preview");
await until(() => $(".rail .ticket.cart"), "cart ticket on the rail");
await until(() => /tool call/.test($(".trace summary")?.textContent ?? ""), "tool trace");
step("chat streams tool trace, preview card and live cart ticket");

click(card);
await until(() => $(".tracking .ticket.order") && $(".rail .ticket.order"), "tracking ticket");
step("confirm button places the order; tracking appears in chat and on the rail");
await until(() => $('.rail .ticket.order[data-status="DELIVERED"]'), "live DELIVERED update", 30000);
step("live stream pushes status through to DELIVERED without reload");

await say("Order 10 masala dosas for the office");
const card2 = await until(() => $(".preview-card .btnrow .place"), "high-value preview");
if (!$(".preview-card .warn-line")) throw new Error("no high-value warning");
const ordersBefore = $$(".rail .ticket.order").length;
click(card2);
const yes = await until(() => $(".quick .btn.primary"), "second confirmation button");
if ($$(".rail .ticket.order:not([data-status='DELIVERED'])").length) throw new Error("placed after one yes!");
step("large order: first confirm does not place; asks for the amount again");
click(yes);
await until(() => $$(".rail .ticket.order").length > ordersBefore, "order after second confirm");
step("second confirm places the large order");

click($$(".top .actions button").find((b) => b.textContent === "Connect assistant"));
click(await until(() => $("#mint"), "mint button"));
const tok = await until(() => $("#new-token"), "token");
if (!tok.textContent.startsWith("tw_")) throw new Error("bad token");
step("connect-assistant dialog mints an MCP token");
click($(".overlay .close"));
click($$(".top .actions button").find((b) => b.textContent === "Sign out"));
await until(() => $(".auth-card"), "signed out");
step("sign out returns to sign-in");

if (errors.length) { console.error("page errors:", errors); process.exit(1); }
console.log("UI smoke test passed");
w.close();
process.exit(0);
