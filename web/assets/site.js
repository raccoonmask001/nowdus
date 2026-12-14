// What every page shares: the wallet in the header, the connection line, toasts, modals,
// dropdowns, copy buttons, token badges and number formats. Trading itself is in /app.js.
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
// Each network's own mark, drawn in full (no defs, so a copy of it anywhere on the page draws alone).
const LOGO = {
  ethereum: '<svg viewBox="0 0 28 28" aria-hidden="true"><circle cx="14" cy="14" r="14" fill="#627EEA"/><path fill="#fff" fill-opacity=".8" d="M8.19 14.77 14 18.21l5.8-3.44-5.8 8.19-5.81-8.19Z"/><path fill="#fff" d="m14 16.93-5.81-3.44L14 4.34l5.81 9.15L14 16.93Z"/></svg>',
  base: '<svg viewBox="0 0 111 111" aria-hidden="true"><circle cx="55.5" cy="55.5" r="55.5" fill="#fff"/><path fill="#0052FF" d="M54.921 110.034c30.438 0 55.113-24.632 55.113-55.017C110.034 24.632 85.359 0 54.921 0 26.043 0 2.353 22.171 0 50.392h72.847v9.25H0c2.353 28.22 26.043 50.392 54.921 50.392Z"/></svg>',
  arbitrum: '<svg viewBox="0 0 40 40" aria-hidden="true"><path fill="#2D374B" d="M0 0h40v40H0z"/><path fill="#28A0F0" d="m26.873 37.192-6.75-10.615 3.782-6.416 8.672 13.676-5.704 3.355ZM34.126 32.79l3.471-5.786-9.238-14.423-3.299 5.596 9.066 14.613Z"/><path fill="#96BEDC" fill-rule="evenodd" d="M0 0h40v40H0zM20 2.5C10.335 2.5 2.5 10.335 2.5 20c0 3.293.91 6.373 2.49 9.004L0 31v9h10v-5.637A17.42 17.42 0 0 0 20 37.5c9.665 0 17.5-7.835 17.5-17.5S29.665 2.5 20 2.5Z"/><path fill="#fff" d="m.52 40.315-4.387-2.524L-4.2 36.6l15.267-23.715c1.042-1.702 3.314-2.25 5.422-2.22l2.475.065L.519 40.315ZM27.38 10.73l-6.523.024L-2.9 50 2 53.5l6.358-10.597 1.402-2.379L27.38 10.73Z"/></svg>',
  bsc: '<svg viewBox="0 0 28 28" aria-hidden="true"><circle cx="14" cy="14" r="14" fill="#F0B90B"/><path fill="#fff" d="m7.694 14 .01 3.702 3.146 1.85v2.168l-4.986-2.924v-5.878L7.694 14Zm0-3.702v2.157l-1.832-1.083V9.214l1.832-1.083 1.841 1.083-1.84 1.084Zm4.47-1.084 1.832-1.083 1.84 1.083-1.84 1.084-1.832-1.084ZM9.018 16.935v-2.168l1.832 1.084v2.157l-1.832-1.073Zm3.146 3.394 1.832 1.084 1.84-1.084v2.157l-1.84 1.084-1.832-1.084V20.33Zm6.3-11.115 1.832-1.083 1.84 1.083v2.158l-1.84 1.083v-2.157l-1.832-1.084Zm1.832 8.488.01-3.702 1.831-1.084v5.879l-4.986 2.924v-2.167l3.145-1.85ZM18.982 16.935l-1.832 1.073v-2.157l1.832-1.084v2.168ZM18.982 11.065l.01 2.168-3.155 1.85v3.712l-1.831 1.073-1.832-1.073v-3.711l-3.155-1.851v-2.168l1.84-1.083 3.135 1.86 3.155-1.86 1.84 1.083h-.007Zm-9.964-3.7 4.977-2.935 4.987 2.935-1.832 1.083-3.154-1.86-3.146 1.86-1.832-1.083Z"/></svg>',
};
export const CHAINS = {
  ethereum: { name: "Ethereum", color: "#627eea", logo: LOGO.ethereum },
  base: { name: "Base", color: "#0052ff", logo: LOGO.base },
  arbitrum: { name: "Arbitrum", color: "#2d374b", logo: LOGO.arbitrum },
  bsc: { name: "BNB Chain", color: "#f0b90b", logo: LOGO.bsc },
  bittensor: { name: "Bittensor", color: "#ffffff", glyph: TAU, ink: "#0b0d12", edge: true },
};
const TOKENS = {
  USDC: { color: "#2775ca", glyph: "$", name: "USD Coin" },
  USDT: { color: "#26a17b", glyph: "₮", name: "Tether USD" },
  DAI: { color: "#f5ac37", glyph: "◈", name: "Dai", ink: "#2a1a00" },
  ETH: { color: "#627eea", logo: LOGO.ethereum, name: "Ether" },
  BNB: { color: "#f0b90b", logo: LOGO.bsc, name: "BNB" },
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
  return `<span class="tok ${size}">${face(t)}${c ? face(c, "chain") : ""}</span>`;
}
// A mark drawn in full, or a glyph on a coloured disc. A white disc (TAO, Bittensor) gets a fine ring
// so it shows on a white page.
const disc = (o) => `background:${o.color};color:${o.ink || "#fff"}${o.edge ? ";box-shadow:inset 0 0 0 1px #d3d7df" : ""}`;
const face = (o, cls = "") => (o.logo ? `<span class="${cls} c logo">${o.logo}</span>`
  : `<span class="${cls} c" style="${disc(o)}">${o.glyph}</span>`);

export function chainBadge(chain, size = "tok-sm") {
  return `<span class="tok ${size}">${face(CHAINS[chain] || { color: "#334", glyph: "?" })}</span>`;
}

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

// ---------- connection ----------
let statsP = null;
export function stats(force = false) {
  if (force || !statsP) statsP = api.get("/api/stats").catch(() => null);
  return statsP;
}
// Nothing shows while the server answers. One miss can be a blip, so look again soon and speak up on the second.
let misses = 0;
function netDown(msg) { const b = $("#net-down"); if (b && b.textContent !== msg) b.textContent = msg; }
async function pulse() {
  if (document.hidden) return;
  if (!navigator.onLine) { netDown("You're offline. This page will update when you're back online."); return; }
  const s = await stats(true);
  misses = s ? 0 : misses + 1;
  if (misses === 1) setTimeout(pulse, 3000);
  netDown(misses >= 2 ? "Can't connect right now. Retrying…" : "");
}
addEventListener("online", pulse);
addEventListener("offline", pulse);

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

// ---------- dropdowns ----------
// Each select.input is drawn as a button and a list in the site's style. The select stays in the
// page, hidden, and is what pages read and set: its value, options and hidden state are mirrored.
// An option may carry data-main, data-note and data-badge for a richer line.
const SEL = Object.getOwnPropertyDescriptors(HTMLSelectElement.prototype);
let pickN = 0;
export function picker(sel) {
  if (sel.dataset.picker) return;
  sel.dataset.picker = "1";
  const id = `pick-${++pickN}`;
  const box = el(`<div class="pick"><button type="button" class="pick-btn" role="combobox" aria-haspopup="listbox" aria-expanded="false" aria-controls="${id}"><span class="pick-val"></span>${icon("chev", "pick-chev")}</button><ul class="pick-list" id="${id}" role="listbox" tabindex="-1" hidden></ul></div>`);
  const btn = box.firstElementChild, list = box.lastElementChild, val = $(".pick-val", btn);
  const name = sel.getAttribute("aria-label");
  if (name) btn.setAttribute("aria-label", name);
  else if (sel.getAttribute("aria-labelledby")) btn.setAttribute("aria-labelledby", sel.getAttribute("aria-labelledby"));
  else if (sel.id) $(`label[for="${sel.id}"]`)?.addEventListener("click", (e) => { e.preventDefault(); btn.focus(); });
  sel.classList.add("pick-src");
  sel.after(box);
  let active = -1, typed = "", typedAt = 0;
  const opts = () => [...sel.options];
  const line = (o) => {
    const d = o.dataset;
    return d.main ? `<span class="pick-main">${esc(d.main)}</span>${d.note ? `<span class="pick-note">${esc(d.note)}</span>` : ""}${d.badge ? `<span class="pick-badge">${esc(d.badge)}</span>` : ""}` : `<span class="pick-main">${esc(o.textContent)}</span>`;
  };
  const draw = () => {
    const o = sel.options[sel.selectedIndex];
    val.innerHTML = o ? line(o) : "";
    box.hidden = sel.hidden;
    btn.disabled = sel.disabled;
    if (!list.hidden) fill();
  };
  const fill = () => {
    list.innerHTML = opts().map((o, i) => `<li role="option" id="${id}-${i}" class="pick-opt${o.disabled ? " off" : ""}" aria-selected="${i === sel.selectedIndex}"${o.disabled ? ' aria-disabled="true"' : ""} data-i="${i}">${icon("check", "pick-tick")}<span class="pick-text">${line(o)}</span></li>`).join("");
    mark(active);
  };
  const mark = (i) => {
    active = i;
    for (const li of list.children) li.classList.toggle("active", Number(li.dataset.i) === i);
    const li = list.children[i];
    if (li) { btn.setAttribute("aria-activedescendant", li.id); li.scrollIntoView({ block: "nearest" }); }
    else btn.removeAttribute("aria-activedescendant");
  };
  // below the button, or above it when there is no room below; moved left if it would leave the screen
  const place = () => {
    box.classList.remove("up");
    list.style.left = "";
    const r = btn.getBoundingClientRect(), h = list.offsetHeight, w = list.offsetWidth;
    if (r.bottom + h + 8 > innerHeight && r.top - h - 8 > 0) box.classList.add("up");
    const over = r.left + w - (document.documentElement.clientWidth - 8);
    if (over > 0) list.style.left = `${-Math.min(over, r.left - 8)}px`;
  };
  const open = () => {
    if (!list.hidden || btn.disabled) return;
    list.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    active = sel.selectedIndex;
    fill();
    place();
    document.addEventListener("pointerdown", outside, true);
  };
  const close = (focus = true) => {
    if (list.hidden) return;
    list.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    btn.removeAttribute("aria-activedescendant");
    document.removeEventListener("pointerdown", outside, true);
    if (focus) btn.focus();
  };
  const outside = (e) => { if (!box.contains(e.target)) close(false); };
  const choose = (i) => {
    const o = sel.options[i];
    if (!o || o.disabled) return;
    const changed = i !== sel.selectedIndex;
    sel.selectedIndex = i;
    close();
    if (changed) { sel.dispatchEvent(new Event("input", { bubbles: true })); sel.dispatchEvent(new Event("change", { bubbles: true })); }
  };
  const step = (from, by) => {
    const os = opts(), n = os.length;
    for (let i = from + by, k = 0; k < n; i += by, k++) {
      const j = Math.max(0, Math.min(n - 1, i));
      if (!os[j].disabled) return j;
      if (j === 0 || j === n - 1) break;
    }
    return from;
  };
  const find = (ch) => {
    const now = Date.now();
    typed = now - typedAt > 700 ? ch : typed + ch;
    typedAt = now;
    const os = opts(), from = list.hidden ? sel.selectedIndex : active, same = [...typed].every((c) => c === typed[0]);
    const q = same ? typed[0] : typed;
    for (let k = 1; k <= os.length; k++) {
      const i = (from + (same || typed.length === 1 ? k : k - 1) + os.length) % os.length;
      if (!os[i].disabled && (os[i].dataset.main || os[i].textContent).trim().toLowerCase().startsWith(q)) return i;
    }
    return -1;
  };
  btn.addEventListener("click", () => (list.hidden ? open() : close()));
  list.addEventListener("pointerdown", (e) => e.preventDefault());
  list.addEventListener("click", (e) => { const li = e.target.closest(".pick-opt"); if (li) choose(Number(li.dataset.i)); });
  list.addEventListener("pointermove", (e) => { const li = e.target.closest(".pick-opt:not(.off)"); if (li && Number(li.dataset.i) !== active) mark(Number(li.dataset.i)); });
  btn.addEventListener("blur", () => close(false));
  btn.addEventListener("keydown", (e) => {
    const shut = list.hidden, n = sel.options.length, k = e.key;
    if (shut) {
      if (["ArrowDown", "ArrowUp", "Enter", " "].includes(k)) { e.preventDefault(); open(); }
      else if (k === "Home" || k === "End") { e.preventDefault(); open(); mark(k === "Home" ? step(-1, 1) : step(n, -1)); }
      else if (k.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { const i = find(k.toLowerCase()); if (i >= 0) { open(); mark(i); } }
      return;
    }
    if (k === "ArrowDown") { e.preventDefault(); mark(step(active, 1)); }
    else if (k === "ArrowUp") { e.preventDefault(); if (e.altKey) choose(active); else mark(step(active, -1)); }
    else if (k === "Home") { e.preventDefault(); mark(step(-1, 1)); }
    else if (k === "End") { e.preventDefault(); mark(step(n, -1)); }
    else if (k === "PageDown") { e.preventDefault(); mark(Math.min(n - 1, active + 10)); }
    else if (k === "PageUp") { e.preventDefault(); mark(Math.max(0, active - 10)); }
    else if (k === "Enter" || k === " ") { e.preventDefault(); choose(active); }
    else if (k === "Escape") { e.preventDefault(); close(); }
    else if (k === "Tab") { choose(active); close(false); }
    else if (k.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { const i = find(k.toLowerCase()); if (i >= 0) mark(i); }
  });
  for (const p of ["value", "selectedIndex"]) {
    Object.defineProperty(sel, p, { configurable: true, get() { return SEL[p].get.call(this); }, set(v) { SEL[p].set.call(this, v); draw(); } });
  }
  new MutationObserver(draw).observe(sel, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["hidden", "disabled", "selected", "data-main", "data-note", "data-badge"] });
  sel.addEventListener("change", draw);
  draw();
}
const pickers = () => { for (const s of $$("select.input")) picker(s); };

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
pickers();
menu();
renderWallet();
restore();
pulse();
toTop();
stackTables();
setInterval(pulse, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { pulse(); if (W.account) refreshHoldings(); } });
setInterval(() => { if (W.account && !document.hidden) refreshHoldings(); }, 20000);
codeCopy();
