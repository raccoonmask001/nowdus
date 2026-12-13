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

// A transaction's hash, linked to the chain's explorer where the site knows one.
export function txLink(cfg, chain, hash) {
  const base = cfg?.explorers?.[chain];
  const text = `<span class="mono">${esc(short(hash, 6))}</span>`;
  return base && /^0x[0-9a-fA-F]{64}$/.test(hash)
    ? `<a class="link tx-link" href="${esc(base)}/tx/${hash}" target="_blank" rel="noopener" title="${esc(hash)}">${text}${icon("external")}</a>`
    : `<span title="${esc(hash)}">${text}</span>`;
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

let modalN = 0;
export function modal(title, body, { wide = false, onClose = null } = {}) {
  const id = `modal-t${++modalN}`;
  const bg = el(`<div class="modal-bg" role="dialog" aria-modal="true" aria-labelledby="${id}"><div class="modal${wide ? " wide" : ""}" tabindex="-1">
    <div class="modal-head"><h3 id="${id}">${esc(title)}</h3><button class="icon-btn" type="button" data-close aria-label="Close">${icon("x")}</button></div>
    <div class="modal-body"></div></div></div>`);
  const content = $(".modal-body", bg);
  if (typeof body === "string") content.innerHTML = body; else content.appendChild(body);
  const back = document.activeElement;
  let open = true;
  const close = () => {
    if (!open) return;
    open = false;
    bg.remove();
    document.removeEventListener("keydown", onKey);
    if (!$(".modal-bg")) document.documentElement.classList.remove("locked");
    back?.focus?.({ preventScroll: true });
    onClose?.();
  };
  const onKey = (e) => {
    if (bg !== $$(".modal-bg").at(-1)) return;  // only the top one
    if (e.key === "Escape") { e.preventDefault(); close(); }
    if (e.key === "Tab") {  // keep focus inside
      const f = $$("button:not([disabled]), a[href], input:not([disabled]), select, textarea, [tabindex]:not([tabindex='-1'])", bg)
        .filter((x) => x.offsetParent !== null);
      if (!f.length) return;
      if (e.shiftKey && document.activeElement === f[0]) { e.preventDefault(); f.at(-1).focus(); }
      else if (!e.shiftKey && document.activeElement === f.at(-1)) { e.preventDefault(); f[0].focus(); }
    }
  };
  bg.addEventListener("click", (e) => { if (e.target === bg || e.target.closest("[data-close]")) close(); });
  document.addEventListener("keydown", onKey);
  document.body.appendChild(bg);
  document.documentElement.classList.add("locked");
  // on a phone, focusing a field would open the keyboard over the list
  const first = matchMedia("(pointer: coarse)").matches ? null : $("input, .opt, button:not([data-close])", content);
  (first || $(".modal", bg)).focus({ preventScroll: true });
  return { el: bg, body: content, close };
}

export async function copy(text, what = "Copied") {
  try { await navigator.clipboard.writeText(text); toast(what, "good", 2000); } catch { toast("Could not copy", "bad"); }
}

// ---------- the wallet ----------
// Loading a page never asks the wallet for anything that can open a window. The address this
// browser used last shows at once, and eth_accounts, which never prompts, confirms it in the
// background. Only a click on Connect asks the wallet (eth_requestAccounts). Wallets are found
// with EIP-6963, so each installed wallet is offered by its name, and the one chosen is kept.
const SAVED = "nowdus.wallet";
const W = { wallet: null, account: null, held: null, entry: null, pending: null, restoring: false, off: null,
  subs: new Set(), found: new Map() };
export const session = {
  get account() { return W.account; },
  get wallet() { return W.wallet; },
  get held() { return W.held; },
  get restoring() { return W.restoring; },
  get name() { return W.entry?.info.name || ""; },
  on(fn) { W.subs.add(fn); fn(); return () => W.subs.delete(fn); },
};
const notify = () => { for (const fn of W.subs) { try { fn(); } catch (e) { console.error(e); } } renderWallet(); };

const saved = () => { try { return JSON.parse(localStorage.getItem(SAVED) || "null"); } catch { return null; } };
const keep = (v) => (v ? localStorage.setItem(SAVED, JSON.stringify(v)) : localStorage.removeItem(SAVED));
if (localStorage.getItem("nowdus.connected")) {  // the flag an older version of this page kept
  localStorage.removeItem("nowdus.connected");
  if (!saved()) keep({ rdns: "injected", account: null });
}

window.addEventListener("eip6963:announceProvider", (e) => {
  const { info, provider } = e.detail || {};
  if (info?.rdns && typeof provider?.request === "function") W.found.set(info.rdns, { info, provider });
});
window.dispatchEvent(new Event("eip6963:requestProvider"));

function injectedName(p) {
  return p.isRabby ? "Rabby" : p.isCoinbaseWallet ? "Coinbase Wallet" : p.isBraveWallet ? "Brave Wallet"
    : p.isTrust || p.isTrustWallet ? "Trust Wallet" : p.isOkxWallet ? "OKX Wallet" : p.isMetaMask ? "MetaMask" : "Browser wallet";
}
function wallets() {
  const list = [...W.found.values()];
  if (!list.length && typeof window.ethereum?.request === "function") {
    list.push({ info: { rdns: "injected", name: injectedName(window.ethereum), icon: "" }, provider: window.ethereum });
  }
  return list;
}
// The saved wallet: some announce themselves a moment after the page starts.
function findWallet(rdns, ms = 700) {
  const pick = () => W.found.get(rdns) || (rdns === "injected" ? wallets()[0] : null);
  return new Promise((resolve) => {
    if (pick()) return resolve(pick());
    const on = () => { if (pick()) done(); };
    const done = () => { window.removeEventListener("eip6963:announceProvider", on); clearTimeout(t); resolve(pick() || null); };
    window.addEventListener("eip6963:announceProvider", on);
    const t = setTimeout(done, ms);
  });
}

const walletIcon = (info, cls = "w-icon") => (/^data:image\/(png|jpeg|webp|gif|svg\+xml)[;,]/.test(info?.icon || "")
  ? `<img class="${cls}" src="${esc(info.icon)}" alt="" width="28" height="28">` : `<span class="${cls} w-generic">${icon("wallet")}</span>`);

function adopt(entry, account, cfg) {
  if (W.entry !== entry) { W.off?.(); W.entry = entry; watch(entry); }
  const same = W.account && W.account.toLowerCase() === account.toLowerCase();
  W.wallet = makeWallet(entry.provider, cfg, account);
  W.account = account;
  if (!same) W.held = null;
  keep({ rdns: entry.info.rdns, account });
  notify();
  refreshHoldings();
}

// The wallet tells the page when its account changes, or when it is unlocked or locked.
function watch(entry) {
  const p = entry.provider;
  if (typeof p.on !== "function") return;
  const changed = async (accts) => {
    if (W.entry !== entry) return;
    if (!accts?.length) { if (W.account) { drop(); toast("Your wallet disconnected from this site", "info", 3500); } return; }
    if (W.account?.toLowerCase() === accts[0].toLowerCase()) return;
    const was = W.account;
    adopt(entry, accts[0], await config());
    if (was) toast(`Switched to ${short(accts[0])}`, "info", 3000);
  };
  p.on("accountsChanged", changed);
  W.off = () => { (p.removeListener || p.off)?.call(p, "accountsChanged", changed); W.off = null; };
}

function drop() {
  W.wallet = null; W.account = null; W.held = null;
  notify();
}

async function restore() {
  const s = saved();
  if (!s) return;
  W.restoring = true; W.pending = s.account;
  notify();
  try {
    const entry = await findWallet(s.rdns);
    if (!entry) { keep(null); return; }  // that wallet is gone from this browser
    W.entry = entry; watch(entry);
    const [a] = (await entry.provider.request({ method: "eth_accounts" })) || [];
    if (a) adopt(entry, a, await config());  // else locked, or access withdrawn: Connect asks again
  } catch { /* the wallet did not answer: Connect asks again */ } finally {
    W.restoring = false; W.pending = null;
    notify();
  }
}

export async function connect() {
  const list = wallets();
  if (!list.length) { noWallet(); return null; }
  if (list.length === 1) return connectWith(list[0]);
  return pickWallet(list);
}

async function connectWith(entry) {
  try {
    const cfg = await config();
    const [a] = (await entry.provider.request({ method: "eth_requestAccounts" })) || [];
    if (!a) throw new Error("The wallet shared no account");
    adopt(entry, a, cfg);
    toast(`Connected ${entry.info.name}`, "good", 2500);
    return a;
  } catch (e) {
    toast(e.code === 4001 ? "Connection cancelled" : e.code === -32002 ? "Your wallet is already asking: open it to approve"
      : String(e.message || e), "bad");
    return null;
  }
}

function pickWallet(list) {
  const last = saved()?.rdns || W.entry?.info.rdns;
  list = [...list].sort((a, b) => (b.info.rdns === last) - (a.info.rdns === last));
  return new Promise((resolve) => {
    let chosen = null;
    const m = modal("Connect a wallet", `<p class="modal-copy">Your wallet signs every step. This site never holds a key and cannot move your coins.</p>
      <div class="opt-list wallet-list">${list.map((w, i) => `<button class="opt" type="button" data-i="${i}">${walletIcon(w.info)}
        <span class="main"><span class="name">${esc(w.info.name)}</span>${w.info.rdns === last ? `<span class="desc">Last used</span>` : ""}</span>${icon("chev-right", "go")}</button>`).join("")}</div>
      <p class="modal-foot">New to wallets? <a class="link" href="https://ethereum.org/en/wallets/find-wallet/" target="_blank" rel="noopener">Find one</a></p>`,
    { onClose: () => resolve(chosen) });
    m.body.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-i]");
      if (!b) return;
      b.disabled = true;
      chosen = await connectWith(list[Number(b.dataset.i)]);
      if (chosen) m.close(); else b.disabled = false;
    });
  });
}

const MOBILE = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
function noWallet() {
  const here = location.href;
  const bare = here.replace(/^https?:\/\//, "");
  const apps = [
    ["MetaMask", `https://metamask.app.link/dapp/${bare}`],
    ["Coinbase Wallet", `https://go.cb-w.com/dapp?cb_url=${encodeURIComponent(here)}`],
    ["Trust Wallet", `https://link.trustwallet.com/open_url?coin_id=60&url=${encodeURIComponent(here)}`],
  ];
  const installs = [["MetaMask", "https://metamask.io/download/"], ["Rabby", "https://rabby.io/"],
    ["Coinbase Wallet", "https://www.coinbase.com/wallet/downloads"]];
  const row = ([name, href]) => `<a class="opt" href="${esc(href)}" target="_blank" rel="noopener"><span class="w-icon w-generic">${icon("wallet")}</span>
    <span class="main"><span class="name">${esc(name)}</span></span>${icon("external", "go")}</a>`;
  modal(MOBILE ? "Open in your wallet app" : "No wallet found", `<div class="modal-copy">
      <p>${MOBILE ? "Phone browsers have no wallet built in. Open this page in your wallet app's browser, then connect there."
        : "Install a browser wallet, then reload this page. Any wallet that works with Ethereum works here."}</p></div>
    <div class="opt-list wallet-list">${(MOBILE ? apps : installs).map(row).join("")}</div>
    <p class="modal-foot">Trading from code instead? Programs use the <a class="link" href="/developers">step API, MCP server or CLI</a>.</p>`);
}

export function disconnect() {
  const p = W.wallet?.provider;
  p?.request({ method: "wallet_revokePermissions", params: [{ eth_accounts: {} }] }).catch(() => {});
  keep(null);
  W.off?.(); W.entry = null;
  drop();
}

export async function refreshHoldings() {
  if (!W.account) return null;
  const who = W.account;
  try {
    const h = await api.get(`/api/holdings/${who}`);
    if (W.account === who) { W.held = h; notify(); }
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

function renderWallet() {
  const slot = $("#wallet-slot");
  if (!slot) return;
  if (!W.account && W.restoring && W.pending) {
    slot.innerHTML = `<span class="chip restoring" aria-busy="true">${avatar(W.pending)}<span>${short(W.pending)}</span></span>`;
    return;
  }
  if (!W.account) {
    slot.innerHTML = W.restoring ? `<span class="chip restoring" aria-busy="true"><span class="skeleton">0x0000…0000</span></span>`
      : `<button class="btn btn-primary" id="connect-btn" type="button">${icon("wallet")}<span>Connect<span class="wide-only"> wallet</span></span></button>`;
    if ($("#connect-btn")) $("#connect-btn").onclick = connect;
    return;
  }
  if ($("#chip")?.dataset.account === W.account) { fillMenu(); return; }  // same account: keep an open menu open
  slot.innerHTML = `<button class="chip" id="chip" type="button" aria-haspopup="menu" aria-expanded="false" data-account="${esc(W.account)}">${avatar(W.account)}<span>${short(W.account)}</span>${icon("chev", "chev")}</button>`;
  $("#chip").onclick = (e) => {
    e.stopPropagation();
    if ($("#wallet-dd")) return closeMenu();
    openMenu(slot);
  };
}

// The menu's balances, drawn again whenever they change.
function fillMenu() {
  if (!$("#wallet-dd")) return;
  const h = W.held, wait = '<span class="skeleton">00000</span>';
  $("#dd-ck").innerHTML = h ? esc(short(h.coldkey, 5)) : wait;
  $("#dd-tao").innerHTML = h ? esc(num(h.tao)) : wait;
  $("#dd-alpha").innerHTML = h ? esc(String(h.alpha.length)) : wait;
  $("#dd-copyck").disabled = !h;
}

function closeMenu() {
  $("#wallet-dd")?.remove();
  $("#chip")?.setAttribute("aria-expanded", "false");
}

async function openMenu(slot) {
  const cfg = await config();
  const many = wallets().length > 1;
  const dd = el(`<div class="dropdown" id="wallet-dd" role="menu">
    <div class="dd-head">
      <div class="dd-addr">${avatar(W.account)}<div><div class="mono">${short(W.account, 6)}</div>
        <div class="mute small dd-wallet">${W.entry ? walletIcon(W.entry.info, "w-icon xs") : ""}${esc(session.name || "Wallet")} · every EVM chain</div></div></div>
      <div class="dd-row"><span>Bittensor coldkey</span><span class="mono" id="dd-ck"></span></div>
      <div class="dd-row"><span>TAO</span><span class="tnum" id="dd-tao"></span></div>
      <div class="dd-row"><span>Alpha positions</span><span class="tnum" id="dd-alpha"></span></div>
    </div>
    <button class="dd-item" role="menuitem" data-act="copy">${icon("copy")}Copy address</button>
    <button class="dd-item" role="menuitem" data-act="copyck" id="dd-copyck">${icon("key")}Copy Bittensor coldkey</button>
    ${cfg.faucet ? `<button class="dd-item" role="menuitem" data-act="faucet">${icon("drop")}Get test coins</button>` : ""}
    <a class="dd-item" role="menuitem" href="/trade#mine">${icon("activity")}My trades</a>
    ${many ? `<button class="dd-item" role="menuitem" data-act="switch">${icon("wallet")}Switch wallet</button>` : ""}
    <button class="dd-item" role="menuitem" data-act="off">${icon("logout")}Disconnect</button>
  </div>`);
  dd.addEventListener("click", (ev) => {
    const act = ev.target.closest("[data-act]")?.dataset.act;
    if (act === "copy") copy(W.account, "Address copied");
    if (act === "copyck" && W.held) copy(W.held.coldkey, "Coldkey copied");
    if (act === "faucet") faucet();
    if (act === "switch") pickWallet(wallets());
    if (act === "off") { disconnect(); toast("Disconnected", "info", 2500); }
    if (act || ev.target.closest("a")) closeMenu();
  });
  closeMenu();
  slot.appendChild(dd);
  fillMenu();
  $("#chip")?.setAttribute("aria-expanded", "true");
  $(".dd-item", dd)?.focus({ preventScroll: true });
}

document.addEventListener("click", (e) => {
  if ($("#wallet-dd") && !e.target.closest("#wallet-dd") && !e.target.closest("#chip")) closeMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && $("#wallet-dd")) { closeMenu(); $("#chip")?.focus(); }
});

// ---------- network pill ----------
let statsP = null;
export function stats(force = false) {
  if (force || !statsP) statsP = api.get("/api/stats").catch(() => null);
  return statsP;
}
const NETWORK = document.body.dataset.network || "Network";
async function pulse() {
  if (document.hidden) return;
  const s = await stats(true);
  const head = s?.epoch?.head;
  for (const d of $$(".net-pill .dot, .nav-foot .dot")) d.classList.toggle("off", !s);
  for (const t of $$(".net-text")) t.textContent = !s ? `${NETWORK} · offline` : head ? `${NETWORK} · block ${head.toLocaleString("en-US")}` : NETWORK;
}

// The pill opens what the site runs on: the chains, Bittensor's block and the epoch.
async function netMenu() {
  const pill = $("#net-pill");
  if ($("#net-dd")) { $("#net-dd").remove(); pill.setAttribute("aria-expanded", "false"); return; }
  const [cfg, s] = await Promise.all([config().catch(() => null), stats()]);
  const e = s?.epoch;
  const len = e ? e.next - e.start : 0, done = e ? Math.min(len, Math.max(0, e.head - e.start)) : 0;
  const chains = cfg ? Object.entries(cfg.chains) : [];
  const dd = el(`<div class="dropdown net-dd" id="net-dd">
    <div class="dd-head">
      <div class="nd-title"><span class="dot${s ? "" : " off"}"></span>${esc(NETWORK)}<span class="mute small">${s ? "online" : "offline"}</span></div>
      ${e ? `<div class="dd-row"><span>Bittensor block</span><span class="tnum">${e.head.toLocaleString("en-US")}</span></div>
      <div class="dd-row"><span>Epoch on subnet ${esc(e.netuid)}</span><span class="tnum">${done} of ${len} blocks</span></div>
      <div class="epoch-bar nd-bar"><i style="width:${len ? (100 * done / len).toFixed(1) : 0}%"></i></div>` : ""}
    </div>
    <div class="nd-chains">${chains.map(([k, c]) => `<div class="dd-row"><span class="nd-chain">${chainBadge(k)}${esc(chainName(k))}</span><span class="mono mute">id ${esc(c.chain_id)}</span></div>`).join("")}</div>
    <a class="dd-item" href="/activity">${icon("activity")}Live orders and trades</a>
    <a class="dd-item" href="/miners">${icon("trophy")}Miners and the epoch</a>
  </div>`);
  pill.parentElement.appendChild(dd);
  pill.setAttribute("aria-expanded", "true");
}
document.addEventListener("click", (e) => {
  if ($("#net-dd") && !e.target.closest("#net-dd") && !e.target.closest("#net-pill")) { $("#net-dd").remove(); $("#net-pill")?.setAttribute("aria-expanded", "false"); }
});
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#net-dd")) { $("#net-dd").remove(); $("#net-pill")?.focus(); } });

// ---------- copy buttons on code ----------
function codeCopy() {
  for (const pre of $$(".prose pre, .code pre")) {
    const box = pre.closest(".code") || pre;
    if (box.querySelector(".copy")) continue;
    const b = el(`<button class="copy copy-float" type="button" aria-label="Copy code">${icon("copy")}<span>Copy</span></button>`);
    b.onclick = () => copy(pre.innerText.trim(), "Copied to clipboard");
    const head = box.querySelector(".code-head");
    if (head) head.appendChild(b); else { box.style.position = "relative"; box.appendChild(b); }
  }
}

// ---------- tables that stack on a phone ----------
// A table.stack shows each row as a small card on a narrow screen; each cell is labelled with its
// column's heading, kept up to date as rows are redrawn.
function stackTables() {
  for (const t of $$("table.tbl.stack")) {
    const heads = $$("thead th", t).map((th) => th.textContent.trim());
    const body = $("tbody", t);
    const label = () => {
      for (const tr of $$("tr", body)) {
        [...tr.children].forEach((td, i) => { if (!td.hasAttribute("colspan") && heads[i]) td.dataset.label = heads[i]; });
      }
    };
    label();
    new MutationObserver(label).observe(body, { childList: true });
  }
}

// ---------- the menu on small screens ----------
function menu() {
  const nav = $("#nav"), btn = $("#menu-btn");
  if (!nav || !btn) return;
  const set = (open) => {
    nav.classList.toggle("open", open);
    btn.setAttribute("aria-expanded", String(open));
    btn.innerHTML = icon(open ? "x" : "menu");
  };
  btn.addEventListener("click", (e) => { e.stopPropagation(); set(!nav.classList.contains("open")); });
  document.addEventListener("click", (e) => { if (nav.classList.contains("open") && !e.target.closest("#nav")) set(false); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && nav.classList.contains("open")) { set(false); btn.focus(); } });
  matchMedia("(min-width: 961px)").addEventListener("change", () => set(false));
}

// ---------- back to top ----------
function toTop() {
  const b = $("#to-top");
  if (!b) return;
  const show = () => { b.hidden = window.scrollY < 1400; };
  addEventListener("scroll", show, { passive: true });
  b.onclick = () => { scrollTo({ top: 0, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" }); $("#main")?.focus({ preventScroll: true }); };
  show();
}

// ---------- start ----------
menu();
$("#net-pill")?.addEventListener("click", (e) => { e.stopPropagation(); netMenu(); });
renderWallet();
restore();
pulse();
toTop();
stackTables();
setInterval(pulse, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { pulse(); if (W.account) refreshHoldings(); } });
setInterval(() => { if (W.account && !document.hidden) refreshHoldings(); }, 20000);
codeCopy();
