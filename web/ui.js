// The page: wires the forms and tables to app.js. All trading logic is in app.js.
import { ASSET, buy, finish, makeApi, makeStore, makeWallet, sell } from "/app.js";

const $ = (id) => document.getElementById(id);
const api = makeApi("");
const store = makeStore(localStorage);
let cfg, wallet, held = null;
const subnetInfo = {};

function text(el, s) { el.textContent = s; return el; }
function row(cells, cls = []) {
  const tr = document.createElement("tr");
  cells.forEach((c, i) => {
    const td = document.createElement("td");
    if (c instanceof Node) td.appendChild(c); else td.textContent = c ?? "";
    if (cls[i]) td.className = cls[i];
    tr.appendChild(td);
  });
  return tr;
}
function log(msg, bad = false) {
  const line = document.createElement("div");
  if (bad) line.className = "err";
  $("log").appendChild(text(line, msg));
  $("log").scrollTop = $("log").scrollHeight;
}
const short = (s) => (s && s.length > 14 ? s.slice(0, 6) + "…" + s.slice(-4) : s);
const fmt = (x, d = 4) => (x === 0 ? "0" : x < 10 ** -d ? x.toExponential(2) : x.toFixed(d).replace(/\.?0+$/, ""));
const debounce = (fn, ms = 350) => { let t; return () => { clearTimeout(t); t = setTimeout(fn, ms); }; };

function fillCoins(chainSel, tokenSel) {
  tokenSel.replaceChildren(...Object.keys(cfg.chains[chainSel.value].tokens).map((t) => new Option(t, t)));
}

async function subnet(n) {
  if (!(n in subnetInfo)) subnetInfo[n] = api.get(`/api/subnet/${n}`).catch(() => null);
  return subnetInfo[n];
}

async function init() {
  cfg = await api.get("/api/config");
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  for (const [c, t] of [["chain", "token"], ["schain", "stoken"]]) {
    $(c).replaceChildren(...outside.map((x) => new Option(x, x)));
    $(c).onchange = () => { fillCoins($(c), $(t)); estimateAll(); };
    fillCoins($(c), $(t));
  }
  if (cfg.service_netuid != null) { $("netuid").value = cfg.service_netuid; $("snetuid").value = cfg.service_netuid; }
  $("connect").onclick = connect;
  $("buy").onclick = onBuy;
  $("sell").onclick = onSell;
  $("tab-buy").onclick = () => tab("buy");
  $("tab-sell").onclick = () => tab("sell");
  $("faucet").onclick = onFaucet;
  $("smax").onclick = onMax;
  $("sasset").onchange = () => { fillFrom(); estimateAll(); };
  $("sfrom").onchange = () => { const h = selectedStake(); if (h) $("snetuid").value = h.netuid; estimateAll(); };
  const est = debounce(estimateAll);
  for (const id of ["netuid", "want", "token", "amount", "snetuid", "stoken", "samount"]) $(id).addEventListener("input", est);
  $("netuid").addEventListener("input", debounce(checkGamma));
  $("want").addEventListener("change", hotkeyHint);
  checkGamma();
  refresh();
  setInterval(refresh, 3000);
  setInterval(showHoldings, 10000);
  showMine();
}

function tab(which) {
  $("tab-buy").classList.toggle("on", which === "buy");
  $("tab-sell").classList.toggle("on", which === "sell");
  $("buyform").hidden = which !== "buy";
  $("sellform").hidden = which !== "sell";
  estimateAll();
}

async function checkGamma() {
  const s = await subnet($("netuid").value);
  const g = $("want").querySelector('option[value="gamma"]');
  g.disabled = !!s && !s.gamma;
  if (g.disabled && $("want").value === "gamma") $("want").value = "alpha";
  hotkeyHint();
  estimateAll();
}

async function hotkeyHint() {
  const s = await subnet($("netuid").value);
  const w = $("want").value;
  $("hotkey").disabled = w === "tao";
  $("hotkey").placeholder = w === "tao" ? "not needed for TAO"
    : w === "gamma" ? "your hotkey, which will spend the Gamma (ss58)"
      : s ? `${short(s.owner_hotkey)}: the subnet owner's, if empty` : "5G…";
}

async function connect() {
  if (!window.ethereum) { log("No wallet found: install one (MetaMask, Rabby, ...)", true); return; }
  wallet = makeWallet(window.ethereum, cfg);
  const a = await wallet.connect();
  $("connect").textContent = short(a);
  $("buy").disabled = false;
  $("sell").disabled = false;
  $("walletbox").hidden = false;
  $("faucet").hidden = !cfg.faucet;
  await showHoldings();
  showMine();
}

async function showHoldings() {
  if (!wallet) return;
  try {
    held = await api.get(`/api/holdings/${wallet.account()}`);
  } catch (e) { return; }
  const items = [["Address", held.address], ["Bittensor coldkey", held.coldkey], ["TAO", fmt(held.tao)]];
  for (const [chain, coins] of Object.entries(held.coins)) {
    const s = Object.entries(coins).filter(([, v]) => v > 0).map(([k, v]) => `${fmt(v, 2)} ${k}`).join(", ");
    items.push([chain, s || "—"]);
  }
  items.push(["Alpha", held.alpha.length ? held.alpha.map((x) => `${fmt(x.alpha)} α on subnet ${x.netuid}`).join(", ") : "—"]);
  $("holdings").replaceChildren(...items.flatMap(([k, v]) => [text(document.createElement("dt"), k), text(document.createElement("dd"), v)]));
  if (!$("coldkey").value) $("coldkey").placeholder = `${short(held.coldkey)} (your wallet's)`;
  fillFrom();
}

function fillFrom() {
  const alpha = $("sasset").value === "alpha";
  $("sfromrow").hidden = !alpha;
  if (!alpha || !held) return;
  const keep = $("sfrom").value;
  const opts = held.alpha.map((x) => new Option(`subnet ${x.netuid} · hotkey ${short(x.hotkey)} · ${fmt(x.alpha)} α`, `${x.netuid}/${x.hotkey}`));
  $("sfrom").replaceChildren(...(opts.length ? opts : [new Option("no alpha in this wallet", "")]));
  if (keep && opts.some((o) => o.value === keep)) $("sfrom").value = keep;
  const h = selectedStake();
  if (h) $("snetuid").value = h.netuid;
}

function selectedStake() {
  const [n, hk] = ($("sfrom").value || "").split("/");
  return held?.alpha.find((x) => String(x.netuid) === n && x.hotkey === hk);
}

function onMax() {
  if (!held) return;
  if ($("sasset").value === "tao") $("samount").value = Math.max(0, held.tao - 1).toFixed(4); // keep 1 TAO for bonds and gas
  else { const h = selectedStake(); if (h) $("samount").value = String(Math.floor(h.alpha * 1e9) / 1e9); }
  estimateAll();
}

async function estimateAll() {
  try {
    if (!$("buyform").hidden) {
      if (!$("amount").value) { $("buyest").textContent = ""; return; }
      const q = new URLSearchParams({ kind: "buy", netuid: $("netuid").value, chain: $("chain").value, token: $("token").value,
        amount: $("amount").value, want: $("want").value });
      const e = await api.get(`/api/estimate?${q}`);
      $("buyest").textContent = `Pool now: ${fmt(e.pool_out)} ${ASSET[e.want]} for ${fmt(e.usd, 2)} USD. Fillers quote to beat it.`;
    } else {
      if (!$("samount").value) { $("sellest").textContent = ""; return; }
      const q = new URLSearchParams({ kind: "sell", netuid: $("snetuid").value, asset: $("sasset").value, amount: $("samount").value,
        chain: $("schain").value, token: $("stoken").value });
      const e = await api.get(`/api/estimate?${q}`);
      $("sellest").textContent = `Pool now: ${fmt(e.pool_out, 2)} ${e.token} (${fmt(e.usd, 2)} USD). Fillers quote to beat it.`;
    }
  } catch (e) {
    $(!$("buyform").hidden ? "buyest" : "sellest").textContent = String(e.message || e);
  }
}

async function onFaucet() {
  $("faucet").disabled = true;
  try {
    const r = await api.post("/api/faucet", { address: wallet.account() });
    for (const line of r.gave) log(line);
    await showHoldings();
  } catch (e) { log(String(e.message || e), true); } finally { $("faucet").disabled = false; }
}

async function run(btn, fn) {
  $(btn).disabled = true;
  $("log").replaceChildren();
  try { await fn(); } catch (e) { log(String(e.message || e), true); } finally {
    $(btn).disabled = false;
    showMine();
    showHoldings();
  }
}

async function onBuy() {
  const s = await subnet($("netuid").value);
  await run("buy", () => buy({ netuid: $("netuid").value, chain: $("chain").value, token: $("token").value, amount: $("amount").value,
    want: $("want").value, coldkey: $("coldkey").value.trim() || held?.coldkey || "",
    hotkey: $("want").value === "tao" ? "" : $("hotkey").value.trim() || ($("want").value === "alpha" ? s?.owner_hotkey || "" : "") },
  { api, wallet, store, log, cfg }));
}

async function onSell() {
  const h = selectedStake();
  await run("sell", () => sell({ netuid: $("snetuid").value, asset: $("sasset").value, amount: $("samount").value,
    stakeHotkey: h?.hotkey, chain: $("schain").value, token: $("stoken").value }, { api, wallet, store, log, cfg }));
}

function showMine() {
  const rows = Object.values(store.all()).sort((a, b) => b.t - a.t).map((r) => {
    const open = r.order && !["settled", "delivered", "claimed", "unfilled", "expired", "refunded", "cancelled"].includes(r.status);
    let action = "";
    if (open && wallet) {
      action = text(document.createElement("button"), "Continue");
      action.className = "ghost";
      action.onclick = async () => {
        $("log").replaceChildren();
        try { await finish(r, { api, wallet, store, log, cfg }); } catch (e) { log(String(e.message || e), true); }
        showMine();
      };
    }
    return row([r.order || "—", `${r.kind === "sell" ? "sell" : "buy"}: ${r.what}`, r.status, action]);
  });
  $("mine").replaceChildren(...rows);
}

async function refresh() {
  try {
    const { orders } = await api.get("/api/orders");
    $("ocount").textContent = orders.length;
    $("orders").replaceChildren(...orders.slice().reverse().map((o) => {
      const amount = o.kind === "pay_in" ? `${o.amount / 10 ** cfg.chains[o.chain].tokens[o.token].decimals} ${o.token}`
        : o.asset === "tao" ? `${o.tao / 1e9} TAO` : `${o.alpha / 1e9} α`;
      return row([o.id, o.kind === "pay_in" ? "buy" : "sell", o.netuid, amount, o.status, o.award?.by ?? ""],
        ["", "", "num", "num"]);
    }));
    const m = await api.get("/api/miners");
    const view = (m.miners || []).length || !(m.last?.miners || []).length ? { what: "this epoch so far", ...m } : { what: "last epoch", ...m.last };
    if (view.window) $("window").textContent = `${view.what}, subnet ${m.netuid}: blocks ${view.window[0]}–${view.window[1]}`;
    $("miners").replaceChildren(...(view.miners || []).map((x) =>
      row([`UID ${x.uid}`, x.fills, x.usd.toFixed(2), x.weight.toFixed(4)], ["", "num", "num", "num"])));
    $("trades").replaceChildren(...(m.trades || []).slice(0, 15).map((t) =>
      row([t.kind === "pay_in" ? `buy ${t.lock_kind}` : "sell", t.netuid, t.usd.toFixed(2), t.filler_name || "",
        `${t.improvement_pct >= 0 ? "+" : ""}${t.improvement_pct.toFixed(2)}%`, t.seconds], ["", "num", "num", "", "num", "num"])));
  } catch (e) {
    // the services may be restarting; try again on the next tick
  }
}

init().catch((e) => log(String(e.message || e), true));
