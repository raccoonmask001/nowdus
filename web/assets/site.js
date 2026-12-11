// What every page shares: the wallet in the header, the network pill, toasts, modals, copy
// buttons, token badges and number formats. Trading itself is in /app.js.
import { makeApi, makeStore, makeWallet } from "/app.js";
import { ICONS } from "/assets/icons.js";

export const api = makeApi("");
export const store = makeStore(localStorage);
export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

export function icon(name, cls = "") {
  return `<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ""}</svg>`;
}

export function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

export function el(html) {
  const t = document.createElement("template");
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

let cfgP;
export const config = () => (cfgP ||= api.get("/api/config"));

// ---------- formats ----------
export const short = (a, n = 4) => (a && a.length > 2 * n + 3 ? `${a.slice(0, n + 2)}…${a.slice(-n)}` : a || "");

export function num(x, max = 4) {
  if (x == null || Number.isNaN(x)) return "—";
  if (x === 0) return "0";
  const a = Math.abs(x);
  if (a >= 1e6) return (x / 1e6).toLocaleString("en-US", { maximumFractionDigits: 2 }) + "M";
  const d = a >= 1000 ? 2 : a >= 1 ? Math.min(max, 4) : a >= 0.0001 ? max + 2 : 8;
  if (a < 1e-8) return x.toExponential(2);
  return x.toLocaleString("en-US", { maximumFractionDigits: d });
}

export function usd(x, compact = false) {
  if (x == null || Number.isNaN(x)) return "—";
  if (compact && Math.abs(x) >= 10000) {
    return "$" + Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(x);
  }
  return "$" + x.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

export function pct(x, sign = true) {
  if (x == null || Number.isNaN(x)) return "—";
  return `${sign && x > 0 ? "+" : ""}${x.toFixed(2)}%`;
}

export function ago(t) {
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(t).toLocaleDateString();
}

export function duration(s) {
  if (s == null) return "—";
  if (s < 90) return `${Math.round(s)} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}

// ---------- coins and chains ----------
// The TAO mark: a black tau on white.
const TAU = '<svg viewBox="0 0 16 16" width="62%" height="62%" aria-hidden="true"><path d="M3.2 4.4h9.6M8.4 4.4v6.4c0 1.1.6 1.6 1.6 1.6h.8" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
export const CHAINS = {
  base: { name: "Base", color: "#0052ff", glyph: "" },
  arbitrum: { name: "Arbitrum", color: "#213147", glyph: "A", ink: "#5fb8ff" },
  bsc: { name: "BNB Chain", color: "#f0b90b", glyph: "B", ink: "#1a1400" },
  bittensor: { name: "Bittensor", color: "#ffffff", glyph: TAU, ink: "#0b0d12", edge: true },
};
const TOKENS = {
  USDC: { color: "#2775ca", glyph: "$", name: "USD Coin" },
  USDT: { color: "#26a17b", glyph: "₮", name: "Tether USD" },
  DAI: { color: "#f5ac37", glyph: "◈", name: "Dai", ink: "#2a1a00" },
  ETH: { color: "#627eea", glyph: "Ξ", name: "Ether" },
  BNB: { color: "#f0b90b", glyph: "B", name: "BNB", ink: "#1a1400" },
  TAO: { color: "#ffffff", glyph: TAU, name: "TAO", ink: "#0b0d12", edge: true },
  alpha: { color: "#0d9488", glyph: "α", name: "Alpha" },
  gamma: { color: "#7c4dff", glyph: "γ", name: "Gamma" },
};
export const ASSET_NAME = { gamma: "Gamma", alpha: "alpha", tao: "TAO" };
export const chainName = (c) => CHAINS[c]?.name || c;
export const tokenName = (t) => TOKENS[t]?.name || t;

export function tok(symbol, chain = null, size = "") {
  const t = TOKENS[symbol] || TOKENS[symbol?.toUpperCase?.()] || { color: "#334", glyph: (symbol || "?")[0] };
  const c = chain && CHAINS[chain];
  const sub = c ? `<span class="chain c" style="${disc(c)}">${c.glyph}</span>` : "";
  return `<span class="tok ${size}"><span class="c" style="${disc(t)}">${t.glyph}</span>${sub}</span>`;
}
// A white disc (TAO, Bittensor) gets a fine ring so it shows on a white page.
const disc = (o) => `background:${o.color};color:${o.ink || "#fff"}${o.edge ? ";box-shadow:inset 0 0 0 1px #d3d7df" : ""}`;

export function chainBadge(chain, size = "tok-sm") {
  const c = CHAINS[chain] || { color: "#334", glyph: "?" };
  return `<span class="tok ${size}"><span class="c" style="${disc(c)}">${c.glyph || chainSvg()}</span></span>`;
}
const chainSvg = () => '<svg viewBox="0 0 16 16" width="60%" height="60%"><circle cx="8" cy="8" r="6" fill="#fff"/></svg>';

export function statusPill(status) {
  const s = String(status || "");
  const map = {
    settled: ["good", "Settled"], filled: ["good", "Filled"], delivered: ["good", "Delivered"], claimed: ["good", "Claimed"],
    open: ["info", "Open"], resting: ["info", "Resting"], awarded: ["info", "Matched"], signing: ["info", "Signing"],
    unfilled: ["", "Unfilled"], expired: ["", "Expired"], cancelled: ["", "Cancelled"], refunded: ["warn", "Refunded"],
    posting: ["info", "Posting"], counter_locked: ["info", "Filler locked"], released: ["info", "Completing"],
    no_counter_lock: ["warn", "Filler walked"], bad_lock: ["bad", "Bad lock"], bad_counter_lock: ["bad", "Bad filler lock"],
    bad_award: ["bad", "Bad award"],
  };
  const [cls, label] = map[s] || (s.startsWith("stopped") ? ["bad", "Stopped"] : s.endsWith(" done") ? ["info", "In progress"]
    : ["info", s.replace(/_/g, " ")]);
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

export function avatar(addr) {
  const h = (addr || "0x0").toLowerCase();
  const a = parseInt(h.slice(2, 8), 16) % 360;
  const b = (a + 40 + (parseInt(h.slice(8, 10), 16) % 120)) % 360;
  return `<span class="avatar" style="background:linear-gradient(135deg,hsl(${a} 75% 60%),hsl(${b} 70% 45%))"></span>`;
}

// ---------- toasts and modals ----------
export function toast(msg, kind = "info", ms = 6000) {
  const ico = { good: "check", bad: "alert", info: "info" }[kind] || "info";
  const t = el(`<div class="toast ${kind}">${icon(ico)}<div>${esc(msg)}</div></div>`);
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), ms);
}

export function modal(title, body, { wide = false } = {}) {
  const bg = el(`<div class="modal-bg" role="dialog" aria-modal="true"><div class="modal${wide ? " wide" : ""}">
    <div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn" data-close aria-label="Close">${icon("x")}</button></div>
    <div class="modal-body"></div></div></div>`);
  const content = $(".modal-body", bg);
  if (typeof body === "string") content.innerHTML = body; else content.appendChild(body);
  const close = () => { bg.remove(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  bg.addEventListener("click", (e) => { if (e.target === bg || e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey);
  document.body.appendChild(bg);
  return { el: bg, body: content, close };
}

export async function copy(text, what = "Copied") {
  try { await navigator.clipboard.writeText(text); toast(what, "good", 2000); } catch { toast("Could not copy", "bad"); }
}

// ---------- the wallet ----------
const W = { wallet: null, account: null, held: null, subs: new Set() };
export const session = {
  get account() { return W.account; },
  get wallet() { return W.wallet; },
  get held() { return W.held; },
  on(fn) { W.subs.add(fn); fn(); return () => W.subs.delete(fn); },
};
const notify = () => { for (const fn of W.subs) { try { fn(); } catch (e) { console.error(e); } } renderWallet(); };

export async function connect() {
  if (!window.ethereum) {
    modal("No wallet found", `<div class="modal-copy"><p>Install a browser wallet such as MetaMask or Rabby, then reload this page.</p>
      <p>Trading from code instead? Programs can use the <a class="link" href="/developers">step API, MCP server or CLI</a>.</p></div>`);
    return null;
  }
  try {
    W.wallet = makeWallet(window.ethereum, await config());
    W.account = await W.wallet.connect();
    localStorage.setItem("nowdus.connected", "1");
    notify();
    refreshHoldings();
    return W.account;
  } catch (e) {
    toast(e.code === 4001 ? "Connection cancelled" : String(e.message || e), "bad");
    return null;
  }
}

export function disconnect() {
  localStorage.removeItem("nowdus.connected");
  W.wallet = null; W.account = null; W.held = null;
  notify();
}

export async function refreshHoldings() {
  if (!W.account) return null;
  try {
    W.held = await api.get(`/api/holdings/${W.account}`);
    notify();
  } catch { /* the services may be restarting */ }
  return W.held;
}

export async function faucet() {
  if (!W.account) return;
  toast("Sending test coins…", "info", 3000);
  try {
    const r = await api.post("/api/faucet", { address: W.account });
    toast(`Test coins sent: ${(r.gave || []).length} transfers`, "good");
    await refreshHoldings();
  } catch (e) {
    toast(String(e.message || e).includes("once") || String(e.message || e).includes("429")
      ? "The faucet gives once a minute: try again shortly" : String(e.message || e), "bad");
  }
}

async function restore() {
  if (!window.ethereum || !localStorage.getItem("nowdus.connected")) return;
  try {
    const [a] = await window.ethereum.request({ method: "eth_accounts" });
    if (a) await connect();
  } catch { /* not connected */ }
}

function renderWallet() {
  const slot = $("#wallet-slot");
  if (!slot) return;
  if (!W.account) {
    slot.innerHTML = `<button class="btn btn-primary" id="connect-btn" type="button">${icon("wallet")}<span>Connect wallet</span></button>`;
    $("#connect-btn").onclick = connect;
    return;
  }
  const h = W.held;
  slot.innerHTML = `<button class="chip" id="chip" type="button" aria-haspopup="true">${avatar(W.account)}<span>${short(W.account)}</span>${icon("chev", "chev")}</button>`;
  $("#chip").onclick = (e) => {
    e.stopPropagation();
    const open = $("#wallet-dd");
    if (open) { open.remove(); return; }
    config().then((cfg) => {
      const dd = el(`<div class="dropdown" id="wallet-dd">
        <div class="dd-head">
          <div class="dd-addr">${avatar(W.account)}<div><div class="mono">${short(W.account, 6)}</div><div class="mute small">EVM address · every chain</div></div></div>
          <div class="dd-row"><span>Bittensor coldkey</span><span class="mono">${h ? short(h.coldkey, 5) : "…"}</span></div>
          <div class="dd-row"><span>TAO</span><span class="tnum">${h ? num(h.tao) : "…"}</span></div>
          <div class="dd-row"><span>Alpha positions</span><span class="tnum">${h ? h.alpha.length : "…"}</span></div>
        </div>
        <button class="dd-item" data-act="copy">${icon("copy")}Copy address</button>
        <button class="dd-item" data-act="copyck">${icon("key")}Copy Bittensor coldkey</button>
        ${cfg.faucet ? `<button class="dd-item" data-act="faucet">${icon("drop")}Get test coins</button>` : ""}
        <a class="dd-item" href="/trade#mine">${icon("activity")}My trades</a>
        <button class="dd-item" data-act="off">${icon("logout")}Disconnect</button>
      </div>`);
      dd.addEventListener("click", (ev) => {
        const act = ev.target.closest("[data-act]")?.dataset.act;
        if (act === "copy") copy(W.account, "Address copied");
        if (act === "copyck" && h) copy(h.coldkey, "Coldkey copied");
        if (act === "faucet") faucet();
        if (act === "off") disconnect();
        if (act || ev.target.closest("a")) dd.remove();
      });
      slot.appendChild(dd);
    });
  };
}

document.addEventListener("click", (e) => {
  const dd = $("#wallet-dd");
  if (dd && !e.target.closest("#wallet-dd") && !e.target.closest("#chip")) dd.remove();
});

// ---------- network pill ----------
let statsP = null;
export function stats(force = false) {
  if (force || !statsP) statsP = api.get("/api/stats").catch(() => null);
  return statsP;
}
async function pulse() {
  const s = await stats(true);
  const dot = $("#net-pill .dot");
  if (!dot) return;
  dot.classList.toggle("off", !s);
  $("#net-text").textContent = s?.epoch ? `Local · block ${s.epoch.head.toLocaleString("en-US")}` : s ? "Local network" : "Offline";
}

// ---------- copy buttons on code ----------
function codeCopy() {
  for (const pre of $$(".prose pre, .code pre")) {
    const box = pre.closest(".code") || pre;
    if (box.querySelector(".copy")) continue;
    const b = el(`<button class="copy copy-float" type="button">${icon("copy")}<span>Copy</span></button>`);
    b.onclick = () => copy(pre.innerText.trim(), "Copied to clipboard");
    const head = box.querySelector(".code-head");
    if (head) head.appendChild(b); else { box.style.position = "relative"; box.appendChild(b); }
  }
}

// ---------- start ----------
$("#menu-btn")?.addEventListener("click", () => $("#nav").classList.toggle("open"));
if (window.ethereum?.on) {
  window.ethereum.on("accountsChanged", (accts) => { if (!accts.length) disconnect(); else if (W.account) connect(); });
}
renderWallet();
restore();
pulse();
setInterval(pulse, 15000);
setInterval(() => { if (W.account) refreshHoldings(); }, 20000);
codeCopy();
