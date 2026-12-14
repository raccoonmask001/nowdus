// The trade page: a swap card for buying and selling, a live stepper while a trade runs, the
// wallet's balances, and this browser's trades. The trading itself is app.js (buy, sell, finish).
import { buy, finish, sell } from "/app.js";
import {
  $, $$, ASSET_NAME, ago, api, chainBadge, chainName, config, connect, el, esc, faucet, icon, modal, num, refreshHoldings,
  session, short, statusPill, store, tok, tokenName, txLink, usd,
} from "/assets/site.js";

const PREFS = "nowdus.trade";
const ENDED = ["settled", "filled", "unfilled", "expired", "refunded", "cancelled", "no_counter_lock", "bad_lock",
  "bad_counter_lock", "bad_award"];
const keyOf = (r) => r.hash || r.hashlock; // records from before two secrets have only a hashlock
const signed = (chain, token) => !!cfg.chains[chain]?.tokens?.[token]?.signed;
const S = {
  mode: "buy", coin: { chain: "base", token: "USDC" }, want: "gamma", netuid: null, sellAsset: "alpha", stake: null,
  slip: 3, hotkey: "", alphaHotkeys: {}, est: null, estErr: null, estLoading: false, running: false,
  ...JSON.parse(localStorage.getItem(PREFS) || "{}"),
};
S.running = false; S.est = null; S.estErr = null;
let cfg;
const subnetInfo = {};
let subnetList = [];
let estSeq = 0;

const save = () => {
  localStorage.setItem(PREFS, JSON.stringify({ mode: S.mode, coin: S.coin, want: S.want, netuid: S.netuid,
    sellAsset: S.sellAsset, slip: S.slip, hotkey: S.hotkey, alphaHotkeys: S.alphaHotkeys }));
  shareable();
};
// The address bar names what is on the card, so a link or a reload opens the same swap.
function shareable() {
  const q = new URLSearchParams({ mode: S.mode });
  if (S.mode === "buy") { q.set("want", S.want); if (S.want !== "tao" && S.netuid != null) q.set("netuid", S.netuid); }
  const a = amountText();
  if (S.mode === "buy" && /^\d+(\.\d+)?$/.test(a)) q.set("amount", a);
  history.replaceState(null, "", `${location.pathname}?${q}${location.hash}`);
}
// The hotkey field: Gamma's hotkey is the buyer's own and serves every subnet; alpha's must be
// registered, and is kept per subnet (empty: the subnet owner's). One never fills in for the other.
const hotkeySlot = () => (S.want === "gamma" ? "gamma" : S.want === "alpha" ? `alpha:${S.netuid}` : "");
const savedHotkey = () => (S.want === "gamma" ? S.hotkey : S.want === "alpha" ? S.alphaHotkeys?.[S.netuid] || "" : "");
let hotkeyShown = null;
const amountText = () => $("#pay-amount").value.trim();
const amountNum = () => { const x = Number(amountText()); return Number.isFinite(x) ? x : NaN; };
const feeRate = () => (cfg?.fee_bps ?? 50) / 10000;
const quoteSeconds = () => Math.round(cfg?.quote_window_s ?? 3);
const debounce = (fn, ms = 300) => { let t; return () => { clearTimeout(t); t = setTimeout(fn, ms); }; };
const floorTo = (x, d) => (Math.floor(x * 10 ** d) / 10 ** d).toFixed(d);

function subnet(n) {
  if (!(n in subnetInfo)) subnetInfo[n] = api.get(`/api/subnet/${n}`).catch(() => null);
  return subnetInfo[n];
}

// A subnet's validators by what their stakers earn, best first. Bought alpha is staked with the
// one picked here: the best by default, another listed one, or any hotkey typed in.
const valInfo = {};
function validatorsOf(n) {
  if (!(n in valInfo)) valInfo[n] = api.get(`/api/subnet/${n}/validators`).then((r) => r.validators || []).catch(() => []);
  return valInfo[n];
}
const valLabel = (v, best) => `${v.name || short(v.hotkey, 6)} · ≈${(v.apy * 100).toFixed(1)}% a year${best ? " · best now" : ""}`;

function drawValidators(vs) {
  const sel = $("#validator"), saved = S.alphaHotkeys?.[S.netuid] || "";
  sel.innerHTML = vs.map((v, i) => `<option value="${esc(v.hotkey)}" data-main="${esc(v.name || short(v.hotkey, 6))}" data-note="≈${(v.apy * 100).toFixed(1)}% a year"${i === 0 ? ' data-badge="Best now"' : ""}>${esc(valLabel(v, i === 0))}</option>`).join("")
    + '<option value="other">Another hotkey…</option>';
  sel.value = saved ? (vs.some((v) => v.hotkey === saved) ? saved : "other") : vs.length ? vs[0].hotkey : "other";
  sel.dataset.netuid = S.netuid;
  sel.dataset.listed = vs.length;
  sel.dataset.best = vs[0]?.hotkey || "";
  if (sel.value === "other" && saved && !$("#hotkey").value) $("#hotkey").value = saved;
}

function showStakeChoice() {
  const alpha = S.mode === "buy" && S.want === "alpha";
  const sel = $("#validator"), loaded = Number(sel.dataset.netuid) === S.netuid;
  const other = !loaded || sel.value === "other";
  sel.hidden = !alpha || !loaded;
  $("#hotkey").hidden = alpha && !other;
  if (!alpha) return;
  $("#hotkey-hint").textContent = !loaded ? "Finding the validators that pay their stakers the most…"
    : !other ? "The alpha is staked with this validator for your coldkey; you can unstake or move it any time. "
      + "The yield is an estimate from the last epoch, after the validator's take."
    : Number(sel.dataset.listed) ? "The alpha is staked on this hotkey for your coldkey. It must be registered on the subnet."
    : `No validator on subnet ${S.netuid} pays its stakers now: name a hotkey registered there.`;
}

// The recipient line's hotkey part: the validator's name, or the hotkey typed in.
function recipientKey() {
  if (S.want === "tao") return "";
  const sel = $("#validator"), hk = S.want === "alpha" ? stakeHotkey() : $("#hotkey").value.trim();
  if (S.want === "alpha" && hk && sel.value !== "other" && sel.selectedIndex >= 0) {
    return ` · with ${sel.options[sel.selectedIndex].textContent.split(" · ")[0]}`;
  }
  return hk ? ` · hotkey ${short(hk, 4)}` : "";
}

// The hotkey the alpha goes to: the validator picked, a typed one, or "" (the gateway's best).
function stakeHotkey() {
  const sel = $("#validator");
  if (sel.options.length && sel.value !== "other" && Number(sel.dataset.netuid) === S.netuid) return sel.value;
  return $("#hotkey").value.trim();
}

// ---------- what is being swapped ----------
function payAsset() {
  if (S.mode === "buy") return { sym: S.coin.token, chain: S.coin.chain, name: S.coin.token, sub: chainName(S.coin.chain) };
  if (S.sellAsset === "tao") return { sym: "TAO", chain: "bittensor", name: "TAO", sub: "Bittensor" };
  return { sym: "alpha", chain: "bittensor", name: "alpha", sub: `Subnet ${sellNetuid()}` };
}
function getAsset() {
  if (S.mode === "sell") return { sym: S.coin.token, chain: S.coin.chain, name: S.coin.token, sub: chainName(S.coin.chain) };
  return { sym: S.want === "tao" ? "TAO" : S.want, chain: "bittensor", name: ASSET_NAME[S.want],
    sub: S.want === "tao" ? "Bittensor" : `Subnet ${S.netuid}` };
}
const sellNetuid = () => (S.stake ? S.stake.netuid : S.netuid);

function assetBtn(a) {
  return `${tok(a.sym, a.chain)}<span class="ab-text"><span>${esc(a.name)}</span><span class="sub">${esc(a.sub)}</span></span>${icon("chev", "chev")}`;
}

function payBalance() {
  const h = session.held;
  if (!h) return null;
  if (S.mode === "buy") return h.coins?.[S.coin.chain]?.[S.coin.token] ?? 0;
  if (S.sellAsset === "tao") return h.tao;
  return S.stake ? (h.alpha.find((x) => x.netuid === S.stake.netuid && x.hotkey === S.stake.hotkey)?.alpha ?? 0) : null;
}

function maxAmount() {
  const b = payBalance();
  if (b == null) return null;
  if (S.mode === "buy") {
    const native = cfg.chains[S.coin.chain].native === S.coin.token;
    return Math.max(0, native ? b - 0.01 : b); // keep some of the native coin for gas
  }
  if (S.sellAsset === "tao") return Math.max(0, b - 0.01); // keep a little TAO for gas
  return b;
}

// ---------- drawing the card ----------
function autoStake() {
  // selling alpha: the wallet's stake on this subnet, or its first, until the user picks one
  const h = session.held;
  if (S.stake && h && !h.alpha.some((x) => x.netuid === S.stake.netuid && x.hotkey === S.stake.hotkey)) S.stake = null;
  if (S.stake || !h?.alpha.length) return;
  const a = h.alpha.find((x) => x.netuid === S.netuid) || h.alpha[0];
  S.stake = { netuid: a.netuid, hotkey: a.hotkey };
}

function render() {
  autoStake();
  $$(".seg button[data-mode]").forEach((b) => b.classList.toggle("on", b.dataset.mode === S.mode));
  $("#pay-label").textContent = S.mode === "buy" ? "You pay" : "You sell";
  $("#pay-asset").innerHTML = assetBtn(payAsset());
  $("#get-asset").innerHTML = assetBtn(getAsset());
  const bal = payBalance();
  const decimals = S.mode === "buy" ? 4 : 6;
  $("#pay-bal").innerHTML = bal == null ? "" : `Balance ${num(bal, decimals)}${bal > 0 ? '<button class="max" id="max" type="button">MAX</button>' : ""}`;
  const mx = $("#max");
  if (mx) mx.onclick = () => { const m = maxAmount(); if (m != null) { $("#pay-amount").value = floorTo(m, S.mode === "buy" ? 6 : 9).replace(/\.?0+$/, ""); onAmount(); } };
  const gh = session.held;
  const getBal = !gh ? null : S.mode === "sell" ? gh.coins?.[S.coin.chain]?.[S.coin.token]
    : S.want === "tao" ? gh.tao : null;
  $("#get-bal").textContent = getBal == null ? "" : `Balance ${num(getBal, 4)}`;
  renderRecipient();
  renderEstimate();
  renderCta();
}

function renderRecipient() {
  const buying = S.mode === "buy";
  $("#f-coldkey").hidden = !buying;
  $("#f-hotkey").hidden = !buying || S.want === "tao";
  $("#f-payout").hidden = buying;
  const h = session.held;
  $("#coldkey").placeholder = h ? `${short(h.coldkey, 6)} (your wallet's account)` : "your wallet's own Bittensor account";
  if (buying && S.want === "gamma") {
    $("#hotkey-label").textContent = "Your hotkey";
    $("#hotkey").placeholder = "5… your hotkey (no registration needed)";
    $("#hotkey-hint").textContent = `Needed for Gamma: a hotkey you hold, new or already the coldkey's. It need not be registered on subnet ${S.netuid}; it is the key that spends the Gamma at the subnet's services.`;
  } else if (buying && S.want === "alpha") {
    $("#hotkey-label").textContent = "Stake with";
    $("#hotkey").placeholder = "5… a hotkey registered on this subnet";
    const n = S.netuid;
    if (Number($("#validator").dataset.netuid) !== n) {
      $("#validator").innerHTML = "";
      validatorsOf(n).then((vs) => { if (S.want === "alpha" && S.netuid === n) { drawValidators(vs); renderRecipient(); renderCta(); } });
    }
  }
  showStakeChoice();
  if (hotkeyShown !== hotkeySlot()) { hotkeyShown = hotkeySlot(); $("#hotkey").value = savedHotkey(); }
  $("#payout").textContent = session.account ? `${short(session.account, 6)} on ${chainName(S.coin.chain)}` : "your wallet";
  const ck = $("#coldkey").value.trim();
  $("#recipient-sum").textContent = buying
    ? `to ${ck ? short(ck, 5) : h ? short(h.coldkey, 5) : "your account"}${recipientKey()}`
    : `to ${session.account ? short(session.account, 4) : "your wallet"} on ${chainName(S.coin.chain)}`;
}

function expected() {
  return S.est ? S.est.pool_out * (1 - feeRate()) : null;
}

function renderEstimate() {
  const x = amountNum();
  const out = $("#get-amount");
  out.classList.toggle("loading", S.estLoading);
  if (!amountText() || !(x > 0)) {
    out.value = ""; $("#pay-usd").textContent = ""; $("#get-usd").textContent = ""; $("#details").hidden = true; return;
  }
  if (S.estErr || !S.est) {
    out.value = S.estLoading ? "…" : ""; $("#details").hidden = true; $("#get-usd").textContent = ""; return;
  }
  const e = S.est, got = expected();
  const gd = S.mode === "buy" ? 6 : 4;
  out.value = num(got, gd);
  $("#pay-usd").textContent = `≈ ${usd(e.usd)}`;
  $("#get-usd").textContent = `≈ ${usd(e.usd * (1 - feeRate()))}`;
  const pay = payAsset(), get = getAsset();
  $("#d-rate").textContent = S.mode === "buy"
    ? `1 ${get.name} ≈ ${num(x / got, 6)} ${pay.name}`
    : `1 ${pay.name} ≈ ${num(got / x, 4)} ${get.name}`;
  $("#d-min").textContent = `${num(got * (1 - S.slip / 100), gd)} ${get.name} (${S.slip}% slippage)`;
  const coinAmount = S.mode === "buy" ? x : got;
  $("#d-fee").textContent = `${(cfg.fee_bps / 100).toFixed(1)}% · ${num(coinAmount * feeRate(), 4)} ${S.coin.token}`;
  $("#d-bond").textContent = S.mode === "buy"
    ? (signed(S.coin.chain, S.coin.token) ? "None: one signature, the filler pays the gas"
      : `A little ${cfg.chains[S.coin.chain].native} for gas on ${chainName(S.coin.chain)}`)
    : "A little TAO for gas on Bittensor";
  $("#details").hidden = false;
}

function notice(kind, html) {
  $("#form-notice").innerHTML = html ? `<div class="notice ${kind}">${icon(kind === "err" ? "alert" : "info")}<div>${html}</div></div>` : "";
}

let ctaAction = null;
function renderCta() {
  const b = $("#cta");
  const set = (label, action = null, disabled = !action) => { b.textContent = label; b.disabled = disabled; ctaAction = action; };
  notice("", "");
  if (S.running) return set("Trade in progress…");
  if (!session.account) return session.restoring ? set("Connecting your wallet…") : set("Connect wallet", connect, false);
  const x = amountNum();
  if (S.mode === "sell" && S.sellAsset === "alpha" && !S.stake) return set("Choose the alpha to sell", pickSell, false);
  if (!amountText()) return set("Enter an amount");
  if (!(x > 0)) return set("Enter a valid amount");
  if (S.estErr) { notice("err", esc(S.estErr)); return set(S.estErr.includes("Gamma off") ? `Gamma is off on subnet ${S.netuid}` : "No price for this swap"); }
  const bal = payBalance();
  if (bal != null && x > bal + 1e-12) return set(`Not enough ${payAsset().name}`);
  if (S.est && cfg.max_usd && S.est.usd > cfg.max_usd) return set(`Above the ${usd(cfg.max_usd)} limit per trade`);
  const h = session.held;
  if (h && S.est) {
    const native = cfg.chains[S.coin.chain].native;
    if (S.mode === "buy" && !signed(S.coin.chain, S.coin.token) && (h.coins?.[S.coin.chain]?.[native] ?? 0) < 0.0001) {
      notice("warn", `You need a little ${native} on ${chainName(S.coin.chain)} for gas to lock ${S.coin.token}.`);
    }
    if (S.mode === "sell" && h.tao < 0.005) {
      notice("warn", `You need a little TAO on Bittensor for gas.${cfg.faucet ? " Use <b>Get test coins</b> in the wallet panel." : ""}`);
    }
  }
  if (S.mode === "buy" && S.want === "gamma" && !$("#hotkey").value.trim()) {
    return set("Add your hotkey", () => { $("#recipient").open = true; $("#hotkey").focus(); }, false);
  }
  if (S.mode === "buy" && S.want === "alpha" && Number($("#validator").dataset.netuid) === S.netuid && !stakeHotkey()) {
    return set("Add the hotkey to stake on", () => { $("#recipient").open = true; $("#hotkey").focus(); }, false);
  }
  if (S.estLoading || !S.est) return set("Getting a price…");
  const label = S.mode === "buy" ? `Buy ${ASSET_NAME[S.want]}` : `Sell ${payAsset().name}`;
  return set(label, review, false);
}

// ---------- estimates ----------
async function estimate() {
  const x = amountNum();
  const seq = ++estSeq;
  if (!amountText() || !(x > 0)) { S.est = null; S.estErr = null; S.estLoading = false; render(); return; }
  S.estLoading = true; renderEstimate(); renderCta();
  const q = S.mode === "buy"
    ? { kind: "buy", netuid: S.netuid, chain: S.coin.chain, token: S.coin.token, amount: amountText(), want: S.want }
    : { kind: "sell", netuid: sellNetuid(), asset: S.sellAsset, amount: amountText(), chain: S.coin.chain, token: S.coin.token };
  try {
    const e = await api.get(`/api/estimate?${new URLSearchParams(q)}`);
    if (seq !== estSeq) return;
    S.est = e; S.estErr = null;
  } catch (err) {
    if (seq !== estSeq) return;
    S.est = null;
    S.estErr = String(err.message || err).replace(/^bad request: \w+: /, "");
  }
  S.estLoading = false;
  render();
}
const estimateSoon = debounce(estimate, 350);
function onAmount() {
  const v = $("#pay-amount").value.replace(",", ".").replace(/[^\d.]/g, "").replace(/(\..*)\./g, "$1");
  if (v !== $("#pay-amount").value) $("#pay-amount").value = v;
  S.est = null; S.estLoading = !!v; renderEstimate(); renderCta();
  estimateSoon();
  shareable();
}

// ---------- pickers ----------
function pickCoin() {
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  let chain = S.coin.chain;
  const body = el(`<div><div class="chain-tabs"></div><div class="opt-list"></div></div>`);
  const m = modal(S.mode === "buy" ? "Pay with" : "Receive", body);
  const draw = () => {
    $(".chain-tabs", body).innerHTML = outside.map((c) =>
      `<button type="button" data-chain="${c}" class="${c === chain ? "on" : ""}">${chainBadge(c, "")}${esc(chainName(c))}</button>`).join("");
    const h = session.held;
    $(".opt-list", body).innerHTML = Object.keys(cfg.chains[chain].tokens).map((t) => {
      const b = h?.coins?.[chain]?.[t];
      const on = chain === S.coin.chain && t === S.coin.token;
      return `<button type="button" class="opt${on ? " on" : ""}" data-token="${t}">${tok(t, chain, "tok-lg")}
        <span class="main"><span class="name">${esc(t)}</span><span class="desc">${esc(tokenName(t))} · ${esc(chainName(chain))}</span></span>
        <span class="right tnum">${b == null ? "" : num(b, 4)}</span></button>`;
    }).join("");
  };
  body.addEventListener("click", (e) => {
    const c = e.target.closest("[data-chain]");
    if (c) { chain = c.dataset.chain; draw(); return; }
    const t = e.target.closest("[data-token]");
    if (t) { S.coin = { chain, token: t.dataset.token }; save(); m.close(); S.est = null; render(); estimate(); }
  });
  draw();
}

async function pickWant() {
  const body = el(`<div><div class="pick-label">Asset</div><div class="opt-list" id="pk-assets"></div>
    <div class="pick-label" id="pk-sn-label">Subnet</div>
    <div class="search" id="pk-search-box">${icon("search")}<input class="input" id="pk-search" type="search" inputmode="search" autocomplete="off"
      placeholder="Search by number or symbol" aria-label="Search subnets"></div>
    <div class="opt-list" id="pk-subnets"></div></div>`);
  const m = modal("Receive on Bittensor", body);
  let want = S.want;
  const ASSETS = [
    ["gamma", "Gamma", "Credits a subnet's services accept, deposited for your hotkey"],
    ["alpha", "Alpha", "A subnet's token, staked on a hotkey for your coldkey"],
    ["tao", "TAO", "Bittensor's own coin, sent to your coldkey"],
  ];
  const draw = () => {
    $("#pk-assets", body).innerHTML = ASSETS.map(([k, n, d]) => `<button type="button" class="opt${k === want ? " on" : ""}" data-want="${k}">
      ${tok(k === "tao" ? "TAO" : k, "bittensor", "tok-lg")}<span class="main"><span class="name">${n}</span><span class="desc">${d}</span></span>
      ${k === want ? `<span class="right">${icon("check", "ok")}</span>` : ""}</button>`).join("");
    $("#pk-sn-label", body).hidden = want === "tao";
    $("#pk-search-box", body).hidden = want === "tao";
    $("#pk-subnets", body).hidden = want === "tao";
    drawSubnets();
  };
  // Subnets matching the search; for Gamma, the ones that have it on come first, and the chosen one leads.
  const drawSubnets = () => {
    const q = $("#pk-search", body).value.trim().toLowerCase().replace(/^(sn|subnet)\s*/, "");
    const usable = (s) => !((want === "gamma" && !s.gamma) || (want === "alpha" && s.risk));
    const list = subnetList.filter((s) => !q || String(s.netuid) === q || String(s.netuid).startsWith(q) || (s.symbol || "").toLowerCase().includes(q))
      .sort((a, b) => (b.netuid === S.netuid) - (a.netuid === S.netuid) || usable(b) - usable(a) || a.netuid - b.netuid);
    const shown = list.slice(0, 80);
    $("#pk-subnets", body).innerHTML = !subnetList.length ? `<div class="empty small">Loading subnets…</div>`
      : !list.length ? `<div class="empty small">No subnet matches “${esc(q)}”.</div>`
      : shown.map((s) => {
      const off = (want === "gamma" && !s.gamma) || (want === "alpha" && s.risk);
      const tags = [s.gamma ? '<span class="pill good">Gamma on</span>' : '<span class="pill plain">Gamma off</span>',
        s.ours ? '<span class="pill info plain">nowdus</span>' : "", s.risk ? '<span class="pill warn">Alpha paused</span>' : ""].join(" ");
      return `<button type="button" class="opt${s.netuid === S.netuid && want === S.want ? " on" : ""}" data-netuid="${s.netuid}" ${off ? "disabled" : ""}>
        <span class="sn-sym">${esc(s.symbol || s.netuid)}</span><span class="main"><span class="name">Subnet ${s.netuid}</span>
        <span class="desc">${tags}</span></span></button>`;
    }).join("") + (list.length > shown.length ? `<div class="empty small">${list.length - shown.length} more: search by number or symbol.</div>` : "");
  };
  $("#pk-search", body).addEventListener("input", drawSubnets);
  body.addEventListener("click", (e) => {
    const w = e.target.closest("[data-want]");
    if (w) {
      want = w.dataset.want;
      if (want === "tao") { S.want = "tao"; save(); m.close(); S.est = null; render(); estimate(); return; }
      draw(); return;
    }
    const n = e.target.closest("[data-netuid]");
    if (n && !n.disabled) { S.want = want; S.netuid = Number(n.dataset.netuid); save(); m.close(); S.est = null; render(); estimate(); }
  });
  draw();
  if (!subnetList.length) { await loadSubnets(); draw(); }
}

function pickSell() {
  const body = el(`<div><div class="opt-list" id="pk-sell"></div></div>`);
  const m = modal("Sell from Bittensor", body);
  const h = session.held;
  const rows = [`<button type="button" class="opt${S.sellAsset === "tao" ? " on" : ""}" data-sell="tao">${tok("TAO", "bittensor", "tok-lg")}
    <span class="main"><span class="name">TAO</span><span class="desc">From your wallet's Bittensor account</span></span>
    <span class="right tnum">${h ? num(h.tao, 4) : ""}</span></button>`];
  if (!session.account) rows.push(`<div class="empty small">Connect a wallet to see your alpha.</div>`);
  else if (!h) rows.push(`<div class="empty small">Loading your alpha…</div>`);
  else if (!h.alpha.length) rows.push(`<div class="empty small">No alpha staked by this wallet yet.</div>`);
  else {
    for (const a of h.alpha) {
      const on = S.sellAsset === "alpha" && S.stake?.netuid === a.netuid && S.stake?.hotkey === a.hotkey;
      rows.push(`<button type="button" class="opt${on ? " on" : ""}" data-netuid="${a.netuid}" data-hotkey="${esc(a.hotkey)}">
        ${tok("alpha", "bittensor", "tok-lg")}<span class="main"><span class="name">Alpha · subnet ${a.netuid}</span>
        <span class="desc mono">staked on ${esc(short(a.hotkey, 6))}</span></span><span class="right tnum">${num(a.alpha, 6)}</span></button>`);
    }
  }
  $("#pk-sell", body).innerHTML = rows.join("");
  body.addEventListener("click", (e) => {
    const t = e.target.closest("[data-sell]");
    const a = e.target.closest("[data-hotkey]");
    if (t) { S.sellAsset = "tao"; }
    else if (a) { S.sellAsset = "alpha"; S.stake = { netuid: Number(a.dataset.netuid), hotkey: a.dataset.hotkey }; }
    else return;
    save(); m.close(); S.est = null; render(); estimate();
  });
}

function settings() {
  const body = el(`<div class="settings">
    <div class="pick-label">Slippage</div>
    <p class="mute small">The most the price may move against the estimate. Fillers must quote at least the estimate minus this.</p>
    <div class="seg slip">${[0.5, 1, 3, 5].map((v) => `<button type="button" data-slip="${v}" class="${v === S.slip ? "on" : ""}">${v}%</button>`).join("")}</div>
  </div>`);
  const m = modal("Settings", body);
  body.addEventListener("click", (e) => {
    const b = e.target.closest("[data-slip]");
    if (!b) return;
    S.slip = Number(b.dataset.slip); save(); m.close(); render();
  });
}

// ---------- review and run ----------
function review() {
  const pay = payAsset(), get = getAsset(), got = expected(), x = amountNum();
  const gd = S.mode === "buy" ? 6 : 4;
  const hk = $("#hotkey").value.trim();
  const delivery = S.mode === "buy"
    ? `<div class="drow"><span>Coldkey</span><span class="mono">${esc(short($("#coldkey").value.trim() || session.held?.coldkey || "", 6))}</span></div>
       ${S.want !== "tao" ? `<div class="drow"><span>Hotkey</span><span class="mono">${esc(hk ? short(hk, 6) : "the subnet owner's")}</span></div>` : ""}`
    : `<div class="drow"><span>Paid to</span><span class="mono">${esc(short(session.account, 6))} on ${esc(chainName(S.coin.chain))}</span></div>`;
  const body = el(`<div class="review">
    <div class="rv-row"><div><div class="mute small">You ${S.mode === "buy" ? "pay" : "sell"}</div><div class="rv-amt">${num(x, 6)} ${esc(pay.name)}</div><div class="mute small">${esc(pay.sub)} · ≈ ${usd(S.est.usd)}</div></div>${tok(pay.sym, pay.chain, "tok-lg")}</div>
    <div class="rv-arrow">${icon("down")}</div>
    <div class="rv-row"><div><div class="mute small">You receive about</div><div class="rv-amt">${num(got, gd)} ${esc(get.name)}</div><div class="mute small">${esc(get.sub)} · at least ${num(got * (1 - S.slip / 100), gd)}</div></div>${tok(get.sym, get.chain, "tok-lg")}</div>
    <div class="rv-details">
      <div class="drow"><span>Network fee</span><span>${$("#d-fee").textContent}</span></div>
      <div class="drow"><span>You also need</span><span>${$("#d-bond").textContent}</span></div>
      ${delivery}
    </div>
    <div class="notice">${icon("info")}<div>${S.mode === "buy" && signed(S.coin.chain, S.coin.token)
      ? `Your wallet asks for one signature, which lets the matched miner lock exactly this ${esc(pay.name)} for this trade. Nothing else to send.`
      : "Your wallet asks you to send the lock (and, for a token, an approval first)."} Keep this tab open until it settles, usually a few minutes.</div></div>
    <button class="btn btn-primary btn-lg btn-block" id="rv-go" type="button" style="margin-top:14px">Confirm</button>
  </div>`);
  const m = modal("Review swap", body);
  $("#rv-go", body).onclick = () => { m.close(); start(); };
}

const STEP_TEXT = {
  buy: (r) => [
    ["match", "Find a filler", `Miners quote for about ${quoteSeconds()} seconds; the best price wins.`],
    signed(r.chain, r.token)
      ? ["lock", `Sign to lock your ${r.token}`, `One signature, no gas: the filler sends it. It can only lock this ${r.token} for this trade, and it comes back to you if the trade does not finish.`]
      : ["lock", `Lock your ${r.token || "coin"}`, `On ${chainName(r.chain)}, for the filler only with your secret. It comes back to you if the trade does not finish.`],
    ["release", "Check the filler's lock", "Once its lock on Bittensor is right and final, your secret goes to the filler."],
    ["receive", `Receive ${r.asset || "it"}`, "The filler completes its lock to your coldkey (a keeper does, if it does not)."],
  ],
  sell: (r) => [
    ["match", "Find a filler", `Miners quote for about ${quoteSeconds()} seconds; the best price wins.`],
    ["lock", `Lock your ${r.asset || "alpha"}`, "On Bittensor, for the filler only with your secret. It comes back to you if the trade does not finish."],
    ["release", "Check the filler's lock", `Once its ${r.token || "coin"} lock on ${chainName(r.chain)} is right and final, your secret goes to the filler.`],
    ["receive", `Receive ${r.token || "the coin"}`, `Paid to your address on ${chainName(r.chain)}.`],
  ],
};

function parseWhat(rec) {
  // "100 USDC on base for Gamma on subnet 2" or "0.5 alpha on subnet 2 for USDC on base"
  const w = rec.what || "";
  let m = /^([\d.]+) (\w+) on (\w+) for (\w+) on subnet (\d+)$/.exec(w);
  if (m) return { amount: m[1], token: m[2], chain: m[3], asset: m[4], netuid: m[5] };
  m = /^([\d.]+) (\w+) on subnet (\d+) for (\w+) on (\w+)$/.exec(w);
  if (m) return { amount: m[1], asset: m[2], netuid: m[3], token: m[4], chain: m[5] };
  return {};
}

function progressView(rec, resumed) {
  const r = parseWhat(rec);
  const kind = rec.kind === "sell" ? "sell" : "buy";
  const steps = STEP_TEXT[kind](r);
  const payT = kind === "buy" ? tok(r.token, r.chain, "tok-lg") : tok(r.asset === "TAO" ? "TAO" : "alpha", "bittensor", "tok-lg");
  const getT = kind === "buy" ? tok(r.asset === "TAO" ? "TAO" : (r.asset || "gamma").toLowerCase(), "bittensor", "tok-lg") : tok(r.token, r.chain, "tok-lg");
  const title = kind === "buy" ? `Buying ${r.asset || ""}` : `Selling ${r.amount || ""} ${r.asset || ""}`;
  const sub = kind === "buy" ? `${r.amount} ${r.token} on ${chainName(r.chain)} · subnet ${r.netuid}` : `Subnet ${r.netuid} · paid on ${chainName(r.chain)}`;
  const p = $("#progress");
  p.innerHTML = `<div class="progress-head">
      <div class="ph-pair">${payT}<span class="ph-arrow">${icon("right")}</span>${getT}</div>
      <h3 id="p-title">${esc(title)}</h3><p id="p-sub">${esc(sub)}</p>
    </div>
    <ol class="stepper">${steps.map(([k, t, d]) => `<li data-step="${k}"><span class="mark"></span><div>
      <div class="t">${esc(t)}</div><div class="d">${esc(d)}</div><div class="w"></div><div class="txs"></div></div></li>`).join("")}</ol>
    <div id="p-result"></div>
    <div class="p-actions" id="p-actions"><span class="mute small">${icon("info")} Keep this tab open until the trade settles.</span></div>
    <details class="logdetails"><summary>Technical log</summary><div class="logbox" id="p-log"></div></details>`;
  $("#form").hidden = true; p.hidden = false;
  $("#swap").scrollIntoView({ behavior: "smooth", block: "start" });
  const li = (k) => $(`li[data-step="${k}"]`, p);
  const mark = (k, state) => {
    const x = li(k);
    if (!x) return;
    x.classList.remove("active", "done", "error", "later");
    if (state) x.classList.add(state);
    $(".mark", x).innerHTML = state === "done" ? icon("check") : state === "active" ? icon("loader", "spin")
      : state === "error" ? icon("x") : state === "later" ? icon("clock") : "";
    if (state !== "active") $(".w", x).textContent = "";
  };
  if (resumed) mark("match", "done");
  if (rec.order) $("#p-sub").textContent = `${sub} · order ${rec.order}`;
  const log = (msg) => { const lb = $("#p-log"); lb.textContent += msg + "\n"; lb.scrollTop = lb.scrollHeight; };
  const progress = (ev) => {
    if (ev.phase === "posted") { mark("match", "active"); $("#p-sub").textContent = `${sub} · order ${ev.rec.order}`; }
    if (ev.phase === "awarded") {
      mark("match", "done");
      const a = ev.order.award;
      $(".w", li("match")).textContent = "";
      $(".d", li("match")).textContent = `Matched with miner UID ${a.uid}.`;
      if (kind === "buy") $("#p-title").textContent = `Buying at least ${num(Number(a.out) / 1e9, 6)} ${r.asset}`;
      else $("#p-title").textContent = `Selling ${r.amount} ${r.asset} for ${num(Number(a.amount) / 10 ** (cfg.chains[r.chain]?.tokens?.[r.token]?.decimals ?? 6), 4)} ${r.token}`;
    }
    if (ev.phase === "step") {
      mark(ev.step, ev.state);
      if (ev.why && ev.state === "error") $(".w", li(ev.step)).textContent = ev.why;
    }
    if (ev.phase === "wait") { const w = $(".w", li(ev.step)); if (w) w.textContent = prettyWhy(ev.why); }
    if (ev.phase === "tx" && !ev.hash) {
      $(".txs", li(ev.step)).insertAdjacentHTML("beforeend",
        `<div class="tx"><span class="tag">${esc(ev.what)}</span><span>${esc(chainName(ev.chain))}</span></div>`);
    }
    if (ev.phase === "tx" && ev.hash) {
      $(".txs", li(ev.step)).insertAdjacentHTML("beforeend",
        `<div class="tx"><span class="tag">${esc(ev.what)}</span><span>${esc(chainName(ev.chain))}</span>${txLink(cfg, ev.chain, ev.hash)}</div>`);
    }
  };
  return { log, progress, kind, r };
}

function prettyWhy(why) {
  if (!why) return "Waiting…";
  const w = why.replace(/\s*\(.*\)$/, "");
  return w.charAt(0).toUpperCase() + w.slice(1) + "…";
}

function endView(rec, err, view) {
  const res = $("#p-result"), act = $("#p-actions");
  const ok = ["settled", "filled", "delivered", "claimed"].includes(rec.status) || rec.done?.receive;
  if (!err && ok) {
    const { r, kind } = view;
    const amt = kind === "buy" && rec.out ? `${num(Number(rec.out) / 1e9, 6)} ${r.asset}`
      : kind === "sell" && rec.out ? `${num(Number(rec.out) / 10 ** (rec.decimals ?? 6), 4)} ${r.token}` : "";
    res.innerHTML = `<div class="result"><div class="okmark">${icon("check")}</div><div class="big">${amt ? esc(amt) : "Done"}</div>
      <p class="mute">${kind === "buy" ? "is yours on Bittensor" : `is yours on ${esc(chainName(r.chain))}`}. ${rec.status === "settled" ? "The trade is settled." : "The trade settles in a moment."}</p></div>`;
  } else {
    const open = rec.order && !ENDED.includes(rec.status);
    res.innerHTML = `<div class="notice err">${icon("alert")}<div><b>${open ? "The trade paused" : "The trade did not complete"}.</b> ${esc(err ? String(err.message || err) : rec.status)}
      ${open ? "<br>Your secret is saved in this browser. Continue before the deadline." : rec.done?.lock ? "<br>Your lock comes back to you after its deadline: nothing is lost." : ""}</div></div>`;
  }
  const open = rec.order && rec.hash && !ENDED.includes(rec.status) && !rec.done?.receive;
  act.innerHTML = `${err && open ? '<button class="btn btn-primary" id="p-again" type="button">Continue</button>' : ""}
    <button class="btn btn-secondary" id="p-new" type="button">New trade</button><a class="btn btn-ghost" href="/activity">Activity ${icon("right")}</a>`;
  $("#p-new").onclick = () => { $("#progress").hidden = true; $("#form").hidden = false; S.running = false; render(); };
  const again = $("#p-again");
  if (again) again.onclick = () => resume(rec);
}

async function run(rec, fn, resumed) {
  S.running = true;
  const view = progressView(rec, resumed);
  const ctx = { api, wallet: session.wallet, store, cfg, log: view.log, progress: view.progress };
  let out = rec, err = null;
  try { out = (await fn(ctx)) || rec; } catch (e) { err = e; view.log(String(e.message || e)); }
  const latest = store.all()[keyOf(out) || keyOf(rec)] || out;
  endView(latest, err, view);
  S.running = false;
  renderMine();
  refreshHoldings();
}

async function start() {
  const x = amountText(), got = expected();
  if (!session.held) await refreshHoldings();
  if (S.mode === "buy") {
    const hk = S.want === "tao" ? "" : S.want === "alpha" ? stakeHotkey() : $("#hotkey").value.trim();
    if (S.want === "gamma") S.hotkey = hk;
    if (S.want === "alpha") S.alphaHotkeys = { ...S.alphaHotkeys, [S.netuid]: hk === $("#validator").dataset.best ? "" : hk };
    save();
    const p = { netuid: S.netuid, chain: S.coin.chain, token: S.coin.token, amount: x, want: S.want,
      coldkey: $("#coldkey").value.trim() || session.held?.coldkey || "", hotkey: hk, minOut: floorTo(got * (1 - S.slip / 100), 9) };
    const rec = { what: `${x} ${S.coin.token} on ${S.coin.chain} for ${ASSET_NAME[S.want]} on subnet ${S.netuid}`, kind: "buy" };
    await run(rec, (ctx) => buy(p, ctx), false);
  } else {
    const dec = cfg.chains[S.coin.chain].tokens[S.coin.token].decimals;
    const p = { netuid: sellNetuid(), asset: S.sellAsset, amount: x, stakeHotkey: S.stake?.hotkey, chain: S.coin.chain,
      token: S.coin.token, minAmount: floorTo(got * (1 - S.slip / 100), Math.min(dec, 9)) };
    const rec = { what: `${x} ${ASSET_NAME[S.sellAsset]} on subnet ${sellNetuid()} for ${S.coin.token} on ${S.coin.chain}`, kind: "sell" };
    await run(rec, (ctx) => sell(p, ctx), false);
  }
}

async function resume(rec) {
  if (!session.account) { await connect(); if (!session.account) return; }
  const who = rec.kind === "sell" ? rec.seller : rec.buyer;
  if (who && who.toLowerCase() !== session.account.toLowerCase()) {
    modal("Switch accounts", `<p class="modal-copy">This trade belongs to ${esc(short(who, 6))}. Switch your wallet to that account, then press Continue again.</p>`);
    return;
  }
  window.scrollTo({ top: 0, behavior: "smooth" });
  await run(rec, (ctx) => finish(rec, ctx), true);
}

// ---------- side panels ----------
const SKELETON_ROWS = `<div class="bal-row"><span class="skeleton">Loading balances</span><span class="skeleton">0.00</span></div>`.repeat(3);
function renderWallet() {
  const body = $("#wallet-body"), actions = $("#wallet-actions");
  if (!session.account && session.restoring) {
    actions.innerHTML = "";
    body.innerHTML = SKELETON_ROWS;
    return;
  }
  if (!session.account) {
    actions.innerHTML = "";
    body.innerHTML = `<div class="empty">${icon("wallet")}<div>Connect a wallet to see your balances.</div>
      <button class="btn btn-secondary btn-sm" id="w-connect" type="button" style="margin-top:14px">Connect wallet</button></div>`;
    $("#w-connect").onclick = connect;
    return;
  }
  actions.innerHTML = cfg?.faucet ? `<button class="btn btn-secondary btn-sm" id="w-faucet" type="button">${icon("drop")}Get test coins</button>` : "";
  if ($("#w-faucet")) $("#w-faucet").onclick = async (e) => { e.currentTarget.disabled = true; await faucet(); render(); renderWallet(); };
  const h = session.held;
  if (!h) { body.innerHTML = SKELETON_ROWS; return; }
  const row = (t, name, sub, v, d = 4) => `<div class="bal-row"><span class="cell">${t}<span><div>${esc(name)}</div><div class="mute small">${esc(sub)}</div></span></span><span class="tnum">${num(v, d)}</span></div>`;
  const rows = [row(tok("TAO", "bittensor"), "TAO", "Bittensor", h.tao)];
  for (const a of h.alpha) rows.push(row(tok("alpha", "bittensor"), `Alpha · subnet ${a.netuid}`, `on ${short(a.hotkey, 5)}`, a.alpha, 6));
  let coins = 0;
  for (const [chain, list] of Object.entries(h.coins || {})) {
    for (const [t, v] of Object.entries(list)) {
      if (v > 0) { rows.push(row(tok(t, chain), t, chainName(chain), v)); coins++; }
    }
  }
  body.innerHTML = rows.join("") + (coins ? "" : `<p class="mute small" style="margin-top:12px">No coins on Ethereum, Base, Arbitrum or BNB Chain yet.${cfg?.faucet ? " Get test coins above." : ""}</p>`);
}

function renderMine() {
  const all = Object.values(store.all()).filter((r) => r.order || !["signing", "posting"].includes(r.status)).sort((a, b) => b.t - a.t).slice(0, 8);
  const body = $("#mine-body");
  if (!all.length) {
    body.innerHTML = `<div class="empty">${icon("inbox")}<div>No trades yet. They appear here, and you can continue one after a reload.</div></div>`;
    return;
  }
  body.innerHTML = all.map((r) => {
    const open = r.order && r.hash && !ENDED.includes(r.status) && !r.done?.receive && !String(r.status).startsWith("stopped");
    const mine = session.account && (r.buyer || r.seller || "").toLowerCase() === session.account.toLowerCase();
    const w = parseWhat(r);
    const line = w.asset ? (r.kind === "sell" ? `${w.amount} ${w.asset} → ${w.token}` : `${w.amount} ${w.token} → ${w.asset}`) : r.what;
    const where = w.asset ? `${chainName(w.chain)} · subnet ${w.netuid}` : "";
    return `<div class="trade-item"><div class="ti-main"><div class="what"><span class="kind ${r.kind === "sell" ? "sell" : "buy"}">${r.kind === "sell" ? "Sell" : "Buy"}</span> ${esc(line)}</div>
      <div class="when">${ago(r.t)}${where ? ` · ${esc(where)}` : ""}${r.order ? ` · <span class="mono">${esc(r.order.slice(0, 8))}</span>` : ""}</div></div>
      <div class="ti-side">${statusPill(r.status)}${open && mine && !S.running ? `<button class="btn btn-secondary btn-sm" data-resume="${esc(keyOf(r))}" type="button">Continue</button>` : ""}</div></div>`;
  }).join("");
  if (!S.running) syncEnded(all);
}

// A trade left open in this browser may have ended at the gateway since (it expired, or a keeper
// refunded it): show that, and drop its Continue button.
const syncing = new Set();
async function syncEnded(list) {
  const open = list.filter((r) => r.order && !ENDED.includes(r.status) && !r.done?.receive && !r.done?.settle
    && !syncing.has(r.order));
  if (!open.length) return;
  let changed = false;
  await Promise.all(open.map(async (r) => {
    syncing.add(r.order);
    try {
      const o = await api.get(`/api/orders/${r.order}`);
      if (S.running || !ENDED.includes(o?.status)) return;
      const rec = store.all()[keyOf(r)];
      if (!rec || ENDED.includes(rec.status)) return;
      store.save({ ...rec, status: o.status });
      changed = true;
    } catch { /* the gateway may not know it any more: leave it */ } finally { syncing.delete(r.order); }
  }));
  if (changed) renderMine();
}

async function loadSubnets() {
  try { subnetList = (await api.get("/api/subnets")).subnets; } catch { subnetList = []; }
}

// ---------- start ----------
async function init() {
  cfg = await config();
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  if (!cfg.chains[S.coin.chain]?.tokens?.[S.coin.token]) S.coin = { chain: outside[0], token: Object.keys(cfg.chains[outside[0]].tokens).find((t) => t === "USDC") || Object.keys(cfg.chains[outside[0]].tokens)[0] };
  if (S.netuid == null) S.netuid = cfg.service_netuid ?? 2;
  const q = new URLSearchParams(location.search);
  if (q.get("mode") === "sell" || q.get("mode") === "buy") S.mode = q.get("mode");
  if (q.get("want") in ASSET_NAME) S.want = q.get("want");
  if (q.get("netuid")) S.netuid = Number(q.get("netuid"));
  if (/^\d+(\.\d+)?$/.test(q.get("amount") || "")) { S.mode = "buy"; $("#pay-amount").value = q.get("amount"); }
  // Gamma may be off on this subnet: then buy alpha instead. The card does not wait for the answer.
  const first = S.netuid;
  subnet(first).then((sn) => {
    if (!sn || sn.gamma || S.want !== "gamma" || S.netuid !== first || S.running) return;
    S.want = "alpha"; S.est = null;
    render(); estimate();
  });

  $$(".seg button[data-mode]").forEach((b) => { b.onclick = () => { S.mode = b.dataset.mode; S.est = null; save(); render(); estimate(); }; });
  $("#flip").onclick = () => { S.mode = S.mode === "buy" ? "sell" : "buy"; S.est = null; save(); render(); estimate(); };
  $("#pay-amount").addEventListener("input", onAmount);
  $("#pay-asset").onclick = () => (S.mode === "buy" ? pickCoin() : pickSell());
  $("#get-asset").onclick = () => (S.mode === "buy" ? pickWant() : pickCoin());
  $("#settings-btn").onclick = settings;
  $("#cta").onclick = () => ctaAction && ctaAction();
  $("#pay-amount").addEventListener("keydown", (e) => { if (e.key === "Enter" && !$("#cta").disabled) { e.preventDefault(); $("#cta").click(); } });
  $$("[data-quote-s]").forEach((x) => { x.textContent = quoteSeconds(); });
  // a price goes stale: ask again every 20 s while an amount waits on the card
  setInterval(() => { if (amountText() && !S.running && !S.estLoading && !document.hidden && !$(".modal-bg")) estimate(); }, 20000);
  for (const id of ["coldkey", "hotkey"]) $(`#${id}`).addEventListener("input", () => { renderRecipient(); renderCta(); });
  $("#validator").addEventListener("change", () => { renderRecipient(); renderCta(); if ($("#validator").value === "other") $("#hotkey").focus(); });
  $("#mine-body").addEventListener("click", (e) => {
    const b = e.target.closest("[data-resume]");
    if (b) resume(store.all()[b.dataset.resume]);
  });
  session.on(() => {
    if (!S.running) render();
    renderWallet();
    renderMine();
  });
  loadSubnets();
  render();
  if (amountText()) estimate();
}

init();
